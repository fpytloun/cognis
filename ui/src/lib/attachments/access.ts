import { getContext, setContext } from 'svelte';
import type { ArtifactTextPreview } from '$lib/types/api';

/** A published attachment can be read without access to its private source document. */
export interface AttachmentAccess {
  signedUrl: (id: string, ttl?: number, mode?: 'download' | 'view', signal?: AbortSignal) => Promise<{ url: string }>;
  textPreview: (id: string) => Promise<ArtifactTextPreview>;
  documentAccess: boolean;
}

const attachmentAccess = Symbol('attachment-access');

export function provideAttachmentAccess(access: AttachmentAccess): void {
  setContext(attachmentAccess, access);
}

export function getAttachmentAccess(): AttachmentAccess | undefined {
  return getContext<AttachmentAccess | undefined>(attachmentAccess);
}
