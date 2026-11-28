import type { AttachmentRef } from '$lib/types/api';
import { CoordinationUnavailableError, type DocumentLease } from '$lib/document-coordination';
import type { DocumentDrafts, CompositeSubmission } from '$lib/offline/document-drafts';
import { compositeDraftKey } from '$lib/offline/document-drafts';
import type { ChatV2Outbox, OutboxEntry } from './outbox';
import { attachmentUploads, isUnsendableAttachment, type AttachmentPreparation } from './attachment-uploads';
import { snapshotPersistedMetadata } from './persisted-metadata';
import { sameSubmissionInput } from './submission-input';
import type { ChatMode } from './types';
import type { IncludedFeedback } from '$lib/feedback/types';

export interface ComposerView {
  conversationId: string;
  generation: number;
  draftKey: string | null;
  revision: number;
  input_revision: string;
  chat_mode: ChatMode | null;
  text: string;
  attachments: AttachmentRef[];
  feedback?: IncludedFeedback | null;
}

function attachmentInput(refs: AttachmentRef[]): string {
  // Upload progress is not a user edit. A completing upload must not strand
  // the already-queued input in the composer and invite a second submission.
  return JSON.stringify(refs.map(({ upload_state, upload_progress, upload_error, ...ref }) => ref));
}

/** Composer attachments that failed or were rejected and cannot go out. */
export function unsendableAttachments(attachments: AttachmentRef[]): AttachmentRef[] {
  return attachments.filter(isUnsendableAttachment);
}

/**
 * Whether excluding `exclude` still leaves something to send. A message
 * without text, feedback or any remaining attachment would be rejected.
 */
export function hasSendableInput(view: Pick<ComposerView, 'text' | 'attachments' | 'feedback'>,
  exclude: ReadonlySet<string>): boolean {
  return Boolean(view.text.trim()) || Boolean(view.feedback)
    || view.attachments.some((ref) => !exclude.has(ref.artifact_id));
}

/**
 * Split a send's attachments by the user's "send without" consent: `outgoing`
 * go with the message, reply or command; `held` stay in the composer after
 * it is cleared.
 */
export function partitionExcluded(attachments: AttachmentRef[], exclude: ReadonlySet<string>): {
  outgoing: AttachmentRef[];
  held: AttachmentRef[];
} {
  return {
    outgoing: attachments.filter((ref) => !exclude.has(ref.artifact_id)),
    held: attachments.filter((ref) => exclude.has(ref.artifact_id)),
  };
}

/** Some attachments cannot go out; the input and outbox reservation are kept. */
export class AttachmentPreparationError extends Error {
  constructor(readonly failed: AttachmentPreparation[]) {
    super(`${failed.length === 1 ? `"${failed[0].ref.filename}" cannot be sent`
      : `${failed.length} attachments cannot be sent`}: ${failed[0].error?.message ?? 'unavailable'}. Input retained.`);
    this.name = 'AttachmentPreparationError';
  }
}

/** The normal composer's persistence/consumption boundary. */
export class ComposerSubmission {
  readonly view: ComposerView;
  entry: OutboxEntry;
  private draft: CompositeSubmission | null = null;
  private clearedRevision: number | null = null;
  private prepared = false;
  constructor(view: ComposerView, entry: OutboxEntry, private readonly lease: DocumentLease,
    private readonly uploads: Pick<typeof attachmentUploads, 'prepare'> = attachmentUploads) {
    this.view = snapshotPersistedMetadata(view);
    this.entry = snapshotPersistedMetadata(entry);
  }
  /**
   * Pin the draft, reserve the outbox entry and activate it with the
   * attachments that can go out. `exclude` (artifact ids) leaves attachments
   * the user chose to send without in the draft, but out of the message.
   */
  async prepare(
    drafts: DocumentDrafts,
    outbox: ChatV2Outbox,
    flushPendingDraft?: () => void,
    exclude: ReadonlySet<string> = new Set(),
  ): Promise<OutboxEntry> {
    // Drain view-owned autosave before pinning a revision across durable writes.
    flushPendingDraft?.();
    await this.lease.validate();
    if (!outbox.isDurable()) throw new CoordinationUnavailableError();
    if (!this.view.draftKey) throw new Error('Draft storage is not ready');
    if (!this.view.input_revision) throw new Error('Input revision is unavailable');
    this.draft = await drafts.persistComposite(this.view.draftKey, this.view);
    await this.lease.validate();
    if (!this.draft) throw new Error('Draft changed in another window. Input retained; review it before sending.');
    this.entry = await outbox.reserve(this.entry, { version: 1, draft_key: compositeDraftKey(this.view.draftKey),
      input_revision: this.view.input_revision, input: {
        text: this.view.text, attachments: this.view.attachments, chat_mode: this.view.chat_mode, feedback: this.view.feedback,
      } });
    if (this.entry.status === 'preparing') {
      const outgoing = this.entry.attachments.filter((ref) => !exclude.has(ref.artifact_id));
      // The entry carries the outgoing text, which can differ from the view:
      // a voice-only message sends its transcript, not the empty composer.
      if (!hasSendableInput({ text: this.entry.content, attachments: outgoing, feedback: this.view.feedback }, new Set())) {
        throw new Error('Nothing left to send. Retry or remove the attachments that failed to upload.');
      }
      const prepared = await this.uploads.prepare(outgoing, this.lease);
      await this.lease.validate();
      const failed = prepared.filter((result) => result.error);
      if (failed.length > 0) throw new AttachmentPreparationError(failed);
      this.entry = await outbox.activate(this.entry.client_txn_id, outgoing);
    }
    await this.lease.validate();
    if (!outbox.isDurable()) throw new CoordinationUnavailableError();
    this.prepared = true;
    return this.entry;
  }
  async consume(drafts: DocumentDrafts, current: () => ComposerView, clear: () => void): Promise<boolean> {
    if (!this.prepared || !this.draft || !this.matchesInput(current())) return false;
    const consumed = await drafts.consumeComposite(this.draft, () => this.matchesInput(current()));
    if (!consumed || !this.matchesInput(current())) return false;
    clear();
    this.clearedRevision = current().revision;
    return true;
  }
  canResize(current: ComposerView): boolean {
    return this.clearedRevision !== null && this.isCurrentView(current)
      // Held (unsendable) attachments may stay after the clear.
      && current.revision === this.clearedRevision && current.text === ''
      && current.attachments.every(isUnsendableAttachment) && !current.feedback;
  }
  isCurrentView(current: ComposerView): boolean {
    try { this.lease.assertCurrent(); } catch { return false; }
    return current.conversationId === this.view.conversationId
      && current.generation === this.view.generation && current.draftKey === this.view.draftKey;
  }
  matchesInput(current: ComposerView): boolean {
    return this.isCurrentView(current) && current.revision === this.view.revision
      && current.input_revision === this.view.input_revision
      && sameSubmissionInput(current, this.view);
  }
}
