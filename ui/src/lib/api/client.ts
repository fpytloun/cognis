import { apiUrl } from '$lib/config';
import type { SpeechCapabilities, SpeechStreamEvent } from '$lib/speech';
import type { EntityKind, PalettePage } from '$lib/palette/model';
import type { VideoJob, VideoPolicy } from '$lib/video';
import type { UserDataDeleteResult } from '$lib/user-data-deletion';
import type { AudioJob } from '$lib/types/api';
import {
  libraryQuery, type LibraryFilters, type LibraryKind, type LibraryItem, type LibraryPage, type LibraryGroupsPage, type LibraryGroupBy,
  type StorageBreakdown, type StorageDimension, type StorageGrowth, type StorageLineageOrder, type StorageLineages, type StorageScope, type StorageSummary,
  type DeletionImpact, type RestoreResult, type TrashEntry, type TrashPage, type TrashResult, type TrashScope,
} from '$lib/library';
import type {
  LifecycleRule, LifecycleRuleInput, LifecycleRulePreview, LifecycleRunItemPage, LifecycleRunPage, PreviewRequest, RuleLevel,
} from '$lib/library-rules';
import type { AgentHook, HookAssignment, HookDefinition, HookRun } from '$lib/hooks';
import { documentCoordination, StaleDocumentError } from '$lib/document-coordination';
import { hostAllowsObservation } from '$lib/native/host';
import type { InferenceRoute, InferenceRouteConfig, InferenceRouteScope } from '$lib/inference-routes';
import { reportError } from '$lib/errors';
import { fetchWithTimeout, withRequestDeadline, readJsonWithSignal, cancelResponseOnAbort, isFetchTimeoutError, isReplayableBody } from '$lib/api/fetch';
import { auth } from '$lib/stores/auth';
import { MetadataReadInvalidatedError, metadataReadFlights, type MetadataInvalidationOwner } from '$lib/api/read-flights';
import { loadCompleteWaiting, type WaitingActivity } from '$lib/complete-waiting';
import type { MCPOAuthStatus } from '$lib/mcp-oauth-status';
import type {
  InboxPage,
  ApiKeyCreateResponse,
  Agent,
  AgentGrant,
  AttentionActionDetail,
  AttentionActionResolvePayload,
  AttentionActionResolveResponse,
  DashboardIssuesResponse,
  ProviderMonitor,
  MemoryBackendDescriptor,
  ContextWindowPreview,
  ContextWindowPreviewRequest,
  AttachmentRef,
  AttachmentUploadLimits,
  ChannelAccount,
  ChannelAccountStatus,
    ChannelContact,
    CredentialMetadata,
    CredentialUpsertPayload,
    ChannelMeta,
  ApiErrorResponse,
  ApiKeyMetadata,
  AgentDirectChat,
  BootstrapStatusResponse,
  Conversation,
  ConversationFlatSearchResponse,
  ConversationOpenRequest,
  ConversationSearchResponse,
  ConversationTitleSuggestion,
  CursorPage,
  Deliverable,
  DeliverableShareLink,
  DeliverableRevisions,
  ArtifactRevisions,
  Escalation,
  ExecutorConfig,
  ExecutorCreateRequest,
  ExecutorStatus,
  ExecutorTokenResponse,
  EffectiveToolsPreviewRequest,
  EffectiveToolsResponse,
  ExecutorUpdateRequest,
  ExchangeTokenResponse,
  HealthResponse,
  SearchHealth,
  SearchKind,
  SearchMode,
  IntarisMCPServer,
  IntarisSessionDetail,
  KnowledgebaseModel,
  KnowledgebaseFacetRequest,
  KnowledgebaseFacetResponse,
  KnowledgebaseShareCandidate,
  KnowledgebaseShareModel,
  KnowledgebaseShareRequest,
  KnowledgebaseCreateRequest,
  KnowledgebaseUpdateRequest,
   KnowledgebaseHealth,
   KnowledgebaseCapabilities,
   KnowledgebaseArtifactModel,
   KnowledgebaseAttachRequest,
    KnowledgebaseDocumentDetail,
    KnowledgebaseDocumentListResponse,
   KnowledgebaseDocumentUploadResponse,
  KnowledgebaseDocumentContentResponse,
  KnowledgebaseDocumentConflictPolicy,
  KnowledgebaseIndexJobModel,
  KnowledgebaseSearchRequest,
  KnowledgebaseSearchResponse,
  KnowledgebaseSourceContextRequest,
  KnowledgebaseSourceContextResponse,
  KnowledgebaseDiagnostics,
  KnowledgebaseAskRequest,
  KnowledgebaseAskResponse,
  LocalModelCatalogItem,
  LocalModelCatalogResponse,
  LocalModelCatalogSource,
  LocalModelDeployment,
  LocalModelDeploymentCreate,
  LocalModelDeploymentUpdate,
  LocalModelFitPlan,
  LocalModelFitPlanRequest,
  LocalModelManagedDeploymentCreate,
  LocalModelManagedDeploymentCreateResponse,
  LocalModelOperation,
  LocalModelProviderFindOrCreateResponse,
  LocalModelProviderRecommendation,
  LocalModelSelector,
  LocalModelTargetStatus,
  LLMProvider,
  LLMProviderOAuthStatus,
  CodexUsage,
  ProviderUsage,
  ModelEntry,
  MCPServerConfigResponse,
  MCPServerCreateRequest,
  MCPServerTestResponse,
  MCPServer,
  MCPServerUpdateRequest,
  ManagedConversationActionResponse,
  QueuedMessagesResponse,
  Notification,
  PushSubscriptionPayload,
  PushSubscriptionResponse,
  PushSubscriptionStatusResponse,
  PushSubscriptionTestResponse,
  ModelRouting,
  ProviderTestResult,
  PairingRequest,
  AgentProjectAssignment,
  AgentSkillUsage,
  ResourceVisibility,
  ExecutorScope,
  Project,
  ProjectActivity,
  ProjectAgent,
  ProjectGrantRole,
  ProjectTaskSummary,
  ProjectGrant,
  ProjectSource,
  QuestionSetReply,
  Schedule,
  ScheduleTriggerResponse,
  ScheduleRun,
    SecretMetadata,
  Session,
  SidebarProjection,
  Setting,
  SettingsCategory,
  Skill,
  SkillCreate,
  SkillDecompositionPreview,
  SkillExportResponse,
  SkillImportRequest,
  SkillUpdate,
  SkillVersion,
  SlashCommandSuggestionsResponse,
  SystemDiagnostics,
  StepRun,
  StepProfileDefinition,
  StepProfileReferences,
  SttTranscribeResponse,
  Task,
  TaskBoard,
  TaskBoardColumn,
  TaskBoardItem,
  TaskChatResponse,
  TaskControlChatResponse,
  TaskComment,
  TaskDetail,
  TaskRerunResponse,
  ToolDefinitionSummary,
  TtsSynthesizeRequest,
  TtsSynthesizeResponse,
  UserCreatePayload,
  UserDetail,
  UserPreferences,
  UserSummary,
  UserUpdatePayload,
  VapidPublicKeyResponse,
  WebBackendUpdatePayload,
  WebDefaultsUpdatePayload,
  WebConfigStatus,
  Workflow,
  WorkflowRun
} from '$lib/types/api';
import { isRecord, toErrorMessage } from '$lib/utils';
import { reportRequestFailure, reportRequestSuccess } from '$lib/server-reachability';

export class ApiError extends Error {
  code: string;
  status: number;
  details: Record<string, unknown> | null;
  retryAfterMs?: number;

  constructor(message: string, options: { code?: string; status: number; details?: Record<string, unknown> | null }) {
    super(message);
    this.name = 'ApiError';
    this.code = options.code ?? 'request_error';
    this.status = options.status;
    this.details = options.details ?? null;
  }
}

type RequestOptions = RequestInit & {
  auth?: boolean;
  timeoutMs?: number;
  coalesceMetadata?: boolean;
  invalidationOwner?: MetadataInvalidationOwner;
  /** A POST that only reads (queries, counts) leaves in-flight metadata reads alone. */
  readOnly?: boolean;
};

const UI_LOAD_REQUEST_TIMEOUT_MS = 30_000;
const DISABLE_API_REQUEST_TIMEOUT_MS = 0;

async function readError(response: Response, signal?: AbortSignal | null): Promise<ApiError> {
  let payload: ApiErrorResponse | null = null;

  try {
    payload = (await readJsonWithSignal(response, signal)) as ApiErrorResponse;
  } catch {
    signal?.throwIfAborted();
    payload = null;
  }

  if (payload?.error) {
    return new ApiError(payload.error.message ?? 'Request failed', {
      code: payload.error.code,
      details: payload.error.details ?? null,
      status: response.status
    });
  }

  if (typeof payload?.detail === 'string') {
    return new ApiError(payload.detail, { status: response.status });
  }

  if (isRecord(payload?.detail)) {
    return new ApiError(String(payload.detail.message ?? 'Request failed'), {
      code: typeof payload.detail.code === 'string' ? payload.detail.code : undefined,
      details: isRecord(payload.detail.details) ? payload.detail.details : null,
      status: response.status
    });
  }

  return new ApiError(`Request failed with status ${response.status}`, { status: response.status });
}

export async function request<T>(path: string, options: RequestOptions = {}): Promise<T> {
  const { coalesceMetadata, invalidationOwner = 'transport', readOnly, ...requestOptions } = options;
  if (coalesceMetadata) {
    const lease = documentCoordination().capture();
    const signal = options.signal ? AbortSignal.any([options.signal, lease.signal]) : lease.signal;
    const key = JSON.stringify([apiUrl(path), lease.owner, lease.epoch, options.timeoutMs, invalidationOwner]);
    try {
      return await withRequestDeadline(async consumerSignal => {
        for (;;) {
          try {
            const result = await metadataReadFlights.run(
              key, sharedSignal => request<T>(path, { ...requestOptions, signal: sharedSignal }), consumerSignal,
              invalidationOwner,
            );
            consumerSignal.throwIfAborted();
            lease.assertCurrent();
            return result;
          } catch (error) {
            consumerSignal.throwIfAborted();
            lease.assertCurrent();
            // Invalidations replace the transport, not the consumer's deadline.
            if (!(error instanceof MetadataReadInvalidatedError)) throw error;
          }
        }
      }, { signal, timeoutMs: options.timeoutMs });
    } catch (error) {
      if (isFetchTimeoutError(error)) {
        throw new ApiError(error.message, { code: 'request_timeout', status: 0 });
      }
      throw error;
    }
  }
  const mutates = !readOnly && !['GET', 'HEAD'].includes(options.method ?? 'GET');
  if (mutates) metadataReadFlights.invalidate();
  const requiresAuth = options.auth !== false;
  const lease = requiresAuth ? documentCoordination().capture() : null;
  const signal = lease
    ? (options.signal ? AbortSignal.any([options.signal, lease.signal]) : lease.signal)
    : options.signal;
  let unauthorizedResponse = false;
  try {
    return await withRequestDeadline(
      operationSignal => requestWithinDeadline<T>(
        path, { ...options, signal: operationSignal, timeoutMs: 0 }, lease,
        () => { unauthorizedResponse = true; },
      ),
      { signal, timeoutMs: options.timeoutMs },
    );
  } catch (error) {
    // Session recovery can itself revoke the captured lease. Preserve the
    // server's 401 outcome in that case, but never mask an account switch or
    // navigation cancellation as an authorization failure.
    const normalized = unauthorizedResponse && error instanceof StaleDocumentError
      && !options.signal?.aborted && documentCoordination().owner === null
      ? new ApiError('Your session has expired. Please log in again.', { code: 'unauthorized', status: 401 })
      : isFetchTimeoutError(error)
      ? new ApiError(error.message, { code: 'request_timeout', status: 0 })
      : error;
    reportRequestFailure(normalized);
    throw normalized;
  } finally {
    if (mutates) metadataReadFlights.invalidate();
  }
}

async function requestWithinDeadline<T>(
  path: string,
  options: RequestOptions,
  lease: ReturnType<ReturnType<typeof documentCoordination>['capture']> | null,
  onUnauthorized: () => void,
): Promise<T> {
  const { auth: requiresAuth = true, headers, body, timeoutMs, ...rest } = options;
  const signal = rest.signal;
  const responseOwners: Array<() => void> = [];
  try {
  const nextHeaders = new Headers(headers ?? {});

  if (body && !nextHeaders.has('Content-Type') && !(body instanceof FormData)) {
    nextHeaders.set('Content-Type', 'application/json');
  }

  const send = async (): Promise<Response> => {
      await lease?.validate();
      signal?.throwIfAborted();
      const response = await fetchWithTimeout(apiUrl(path), {
        ...rest,
        signal,
        credentials: 'include',
        headers: nextHeaders,
        body
      }, { timeoutMs });
      responseOwners.push(cancelResponseOnAbort(response, signal));
      await lease?.validate();
      signal?.throwIfAborted();
      // Feed the global connectivity status (see $lib/server-reachability).
      // Gateway/unavailable responses are reported once parsed (below), so
      // critical application 503s (event_store_*) are not mistaken for an
      // unreachable server.
      if (response.status !== 502 && response.status !== 503 && response.status !== 504) {
        reportRequestSuccess();
      }
      return response;
  };

  let response = await send();

  if (response.status === 401 && requiresAuth) {
    onUnauthorized();
    void response.body?.cancel().catch(() => {});
    // The server rejects unauthenticated requests before handling them, so a
    // single retry after a shared session refresh cannot duplicate effects.
    const recovery = await auth.recoverSession();
    signal?.throwIfAborted();
    const retried = recovery === 'valid' && isReplayableBody(body);
    if (retried) {
      await lease?.validate();
      response = await send();
    }
    if (response.status === 401) {
      const sessionRejected = recovery === 'expired' || retried;
      const message = sessionRejected
        ? 'Your session has expired. Please log in again.'
        : 'Could not verify your session. Check your connection.';
    if (sessionRejected && documentCoordination().owner !== null) {
      await lease?.validate();
      signal?.throwIfAborted();
      await auth.clear(message, lease ?? undefined);
    }
      throw new ApiError(message, { code: 'unauthorized', status: 401 });
    }
  }

  if (!response.ok) {
    const error = await readError(response, signal);
    await lease?.validate();
    signal?.throwIfAborted();
    const retryAfter = response.headers.get('Retry-After');
    if (retryAfter) {
      const seconds = Number(retryAfter);
      const delay = Number.isFinite(seconds)
        ? seconds * 1_000 : Date.parse(retryAfter) - Date.now();
      if (Number.isFinite(delay)) error.retryAfterMs = Math.max(0, delay);
    }
    throw error;
  }

  if (response.status === 204) {
    return undefined as T;
  }

  const contentType = response.headers.get('content-type') ?? '';
  if (!contentType.includes('application/json')) {
    return undefined as T;
  }

  const result = (await readJsonWithSignal(response, signal)) as T;
  await lease?.validate();
  signal?.throwIfAborted();
  return result;
  } finally {
    for (const release of responseOwners) release();
  }
}

async function collectCursorPages<T>(fetchPage: (cursor: string | null) => Promise<CursorPage<T>>): Promise<T[]> {
  const items: T[] = [];
  let cursor: string | null = null;

  while (true) {
    const page = await fetchPage(cursor);
    items.push(...page.items);
    if (!page.has_more || !page.cursor) {
      return items;
    }

    cursor = page.cursor;
  }
}

/**
 * Controllers predating Ongoing work controls omit `actions`; during a rolling
 * update such an item simply has no controls. Remove once every supported
 * controller sends the field.
 */
function withBackgroundWorkActions(
  projection: import('$lib/types/api').BackgroundWorkProjection,
): import('$lib/types/api').BackgroundWorkProjection {
  return {
    ...projection,
    items: projection.items.map((item) => (Array.isArray(item.actions) ? item : { ...item, actions: [] })),
  };
}

function encodeQuery(params: Record<string, string | number | boolean | string[] | null | undefined>): string {
  const query = new URLSearchParams();
  for (const [key, value] of Object.entries(params)) {
    if (value === undefined || value === null || value === '') {
      continue;
    }
    if (Array.isArray(value)) {
      for (const item of value) {
        if (item) query.append(key, item);
      }
      continue;
    }
    query.set(key, String(value));
  }

  const serialized = query.toString();
  return serialized ? `?${serialized}` : '';
}

const executorConfigVersions = new Map<string, number>();

function rememberExecutorConfigVersion(executor: ExecutorConfig): ExecutorConfig {
  executorConfigVersions.set(executor.executor_id, executor.desired_config_version);
  return executor;
}

export const api = {
  appContacts: {
    get(id: string, options: { signal?: AbortSignal } = {}): Promise<import('$lib/app-contacts').AppContactView> {
      return request(`/api/v1/app-contacts/${encodeURIComponent(id)}`, options);
    },
    reply(id: string, content: string, clientMessageId: string): Promise<{ status: 'accepted' }> {
      return request(`/api/v1/app-contacts/${encodeURIComponent(id)}/replies`, {
        method: 'POST', body: JSON.stringify({ content, client_message_id: clientMessageId }),
      });
    },
    end(id: string, blockSender: boolean): Promise<{ status: 'ended' }> {
      return request(`/api/v1/app-contacts/${encodeURIComponent(id)}/end`, {
        method: 'POST', body: JSON.stringify({ block_sender: blockSender }),
      });
    },
    deleteQueued(id: string, messageId: string): Promise<{ status: 'deleted' }> {
      return request(
        `/api/v1/app-contacts/${encodeURIComponent(id)}/queued/${encodeURIComponent(messageId)}`,
        { method: 'DELETE' },
      );
    },
    attachment(href: string, mode: 'download' | 'view' = 'download', signal?: AbortSignal): Promise<{ url: string }> {
      return request(`${href}${mode === 'view' ? '?mode=view' : ''}`, { signal });
    },
    textPreview(href: string): Promise<import('$lib/types/api').ArtifactTextPreview> {
      return request(`${href}/text-preview`);
    },
  },
  audioJobs: {
    estimates(contentRef: string, options: { signal?: AbortSignal } = {}): Promise<import('$lib/types/api').PodcastLengthEstimate[]> {
      return request(`/api/v1/audio/jobs/estimates?${new URLSearchParams({ content_ref: contentRef })}`, options);
    },
    context(contentRef: string, options: { signal?: AbortSignal } = {}): Promise<import('$lib/types/api').DocumentAudioContext> {
      return request(`/api/v1/audio/jobs/source?${new URLSearchParams({ content_ref: contentRef })}`, options);
    },
    list(deliverableId: string, options: { signal?: AbortSignal } = {}): Promise<AudioJob[]> {
      return request(`/api/v1/audio/jobs?deliverable_id=${encodeURIComponent(deliverableId)}`, options);
    },
    create(payload: import('$lib/types/api').AudioJobCreateRequest, options: { signal?: AbortSignal } = {}): Promise<AudioJob> {
      return request('/api/v1/audio/jobs', { ...options, method: 'POST', body: JSON.stringify(payload) });
    },
    get(jobId: string, options: { signal?: AbortSignal } = {}): Promise<AudioJob> {
      return request(`/api/v1/audio/jobs/${encodeURIComponent(jobId)}`, options);
    },
    cancel(jobId: string): Promise<AudioJob> {
      return request(`/api/v1/audio/jobs/${encodeURIComponent(jobId)}/cancel`, { method: 'POST' });
    }
  },
  recordings: {
    get(id: string, options: { signal?: AbortSignal } = {}): Promise<import('$lib/types/api').RecordingView> {
      return request(`/api/v1/recordings/${encodeURIComponent(id)}`, options);
    },
    transcript(id: string, options: { signal?: AbortSignal } = {}): Promise<import('$lib/types/api').RecordingTranscript> {
      return request(`/api/v1/recordings/${encodeURIComponent(id)}/transcript`, options);
    },
    patch(id: string, body: import('$lib/types/api').RecordingPatch): Promise<import('$lib/types/api').RecordingView> {
      return request(`/api/v1/recordings/${encodeURIComponent(id)}`, { method: 'PATCH', body: JSON.stringify(body) });
    },
    transcribe(id: string, body: import('$lib/types/api').RecordingTranscriptionCreate): Promise<import('$lib/types/api').RecordingView> {
      return request(`/api/v1/recordings/${encodeURIComponent(id)}/transcriptions`, { method: 'POST', body: JSON.stringify(body) });
    },
    cancel(id: string): Promise<import('$lib/types/api').RecordingView> {
      return request(`/api/v1/recordings/${encodeURIComponent(id)}/cancel`, { method: 'POST' });
    },
    delete(id: string): Promise<void> {
      return request(`/api/v1/recordings/${encodeURIComponent(id)}`, { method: 'DELETE' });
    },
  },
  artifactDocuments: {
    source(ref: string): Promise<import('$lib/artifact-authoring').EditableArtifact> {
      return request(`/api/v1/library/artifacts/${encodeURIComponent(ref)}/edit`);
    },
    create(body: import('$lib/artifact-authoring').ArtifactDraft): Promise<LibraryItem> {
      return request('/api/v1/library/artifacts', { method: 'POST', body: JSON.stringify(body) });
    },
    revise(ref: string, body: import('$lib/artifact-authoring').ArtifactDraft): Promise<LibraryItem> {
      return request(`/api/v1/library/artifacts/${encodeURIComponent(ref)}/revisions`, { method: 'POST', body: JSON.stringify(body) });
    },
    upload(file: File, filename: string, agentIds: string[], projectId?: string): Promise<LibraryItem> {
      const body = new FormData();
      body.set('file', file); body.set('filename', filename); body.set('agent_ids', JSON.stringify(agentIds));
      if (projectId) body.set('project_id', projectId);
      return request('/api/v1/library/artifacts/upload', { method: 'POST', body });
    },
    agents(): Promise<import('$lib/artifact-authoring').AgentAccess[]> { return request('/api/v1/library/agents'); },
    sharing(kind: string, ref: string): Promise<import('$lib/artifact-authoring').DocumentAccess> {
      return request(`/api/v1/library/items/${kind}/${encodeURIComponent(ref)}/sharing`);
    },
    people(kind: 'artifact' | 'deliverable', ref: string): Promise<import('$lib/document-people').DocumentPeople> {
      return request(`/api/v1/library/items/${kind}/${encodeURIComponent(ref)}/people`);
    },
    setPerson(kind: 'artifact' | 'deliverable', ref: string, body: import('$lib/document-people').DocumentPersonRequest): Promise<import('$lib/document-people').DocumentPeople> {
      return request(`/api/v1/library/items/${kind}/${encodeURIComponent(ref)}/people`, { method: 'PUT', body: JSON.stringify(body) });
    },
    setSharing(kind: string, ref: string, agentIds: string[], writeAgentIds: string[] = []): Promise<import('$lib/artifact-authoring').DocumentAccess> {
      return request(`/api/v1/library/items/${kind}/${encodeURIComponent(ref)}/sharing`, { method: 'PUT', body: JSON.stringify({ agent_ids: agentIds, write_agent_ids: writeAgentIds }) });
    },
    publicLink(kind: string, ref: string, options: import('$lib/artifact-authoring').PublicLinkOptions): Promise<import('$lib/artifact-authoring').PublicLink> {
      return request(`/api/v1/library/items/${kind}/${encodeURIComponent(ref)}/public-link`, { method: 'POST', body: JSON.stringify(options) });
    },
  },
  library: {
    commentCounts(refs: string[]): Promise<{ counts: Record<string, number> }> {
      return request('/api/v1/library/comment-counts', { method: 'POST', readOnly: true, body: JSON.stringify({ refs }) });
    },
    favorite(kind: LibraryKind, id: string, favorite: boolean): Promise<LibraryItem> {
      return request(`/api/v1/library/items/${kind}/${encodeURIComponent(id)}/favorite`, { method: 'PUT', body: JSON.stringify({ favorite }) });
    },
    labels(kind: LibraryKind, id: string, labels: Record<string, string>, expected_version: string): Promise<LibraryItem> {
      return request(`/api/v1/library/items/${kind}/${encodeURIComponent(id)}/labels`, { method: 'PUT', body: JSON.stringify({ labels, expected_version }) });
    },
    list(filters: LibraryFilters, cursor?: string, limit?: number): Promise<LibraryPage> {
      return request(`/api/v1/library/items?${libraryQuery({ ...filters, cursor, limit })}`);
    },
    groups(filters: LibraryFilters, group_by: LibraryGroupBy, cursor?: string, limit?: number): Promise<LibraryGroupsPage> {
      return request(`/api/v1/library/groups?${libraryQuery({ ...filters, group_by, cursor, limit })}`);
    },
    item(kind: LibraryKind, id: string): Promise<LibraryItem> {
      return request(`/api/v1/library/items/${kind}/${encodeURIComponent(id)}`);
    },
    content(id: string): Promise<Deliverable> {
      return request(`/api/v1/library/deliverables/${encodeURIComponent(id)}/content`);
    },
    deletionImpact(kind: LibraryKind, id: string, scope: TrashScope = 'document'): Promise<DeletionImpact> {
      return request(`/api/v1/library/items/${kind}/${encodeURIComponent(id)}/deletion-impact?${new URLSearchParams({ scope })}`);
    },
    trash(kind: LibraryKind, id: string, body: { scope: TrashScope; include_exclusive_dependencies: boolean; impact_digest: string }): Promise<TrashResult> {
      return request(`/api/v1/library/items/${kind}/${encodeURIComponent(id)}/trash`, { method: 'POST', body: JSON.stringify(body) });
    },
    trashList(options: { projectId?: string | null; cursor?: string } = {}, limit = 50): Promise<TrashPage> {
      const params = new URLSearchParams({ limit: String(limit) });
      if (options.projectId) params.set('project_id', options.projectId);
      if (options.cursor) params.set('cursor', options.cursor);
      return request(`/api/v1/library/trash?${params}`);
    },
    restore(trashId: string): Promise<RestoreResult> {
      return request(`/api/v1/library/trash/${encodeURIComponent(trashId)}/restore`, { method: 'POST' });
    },
    deleteNow(trashId: string): Promise<TrashEntry> {
      return request(`/api/v1/library/trash/${encodeURIComponent(trashId)}`, { method: 'DELETE' });
    },
    rules: {
      list(level: 'user' | 'applicable' | 'instance'): Promise<LifecycleRule[]> {
        return request(`/api/v1/content-lifecycle/rules?${new URLSearchParams({ level })}`);
      },
      create(rule: LifecycleRuleInput): Promise<LifecycleRule> {
        return request('/api/v1/content-lifecycle/rules', { method: 'POST', body: JSON.stringify(rule) });
      },
      update(ruleId: string, rule: LifecycleRuleInput, expectedRevision: number): Promise<LifecycleRule> {
        return request(`/api/v1/content-lifecycle/rules/${encodeURIComponent(ruleId)}`, {
          method: 'PUT', body: JSON.stringify({ rule, expected_revision: expectedRevision }),
        });
      },
      remove(ruleId: string, expectedRevision: number): Promise<void> {
        const params = new URLSearchParams({ expected_revision: String(expectedRevision) });
        return request(`/api/v1/content-lifecycle/rules/${encodeURIComponent(ruleId)}?${params}`, { method: 'DELETE' });
      },
      reorder(level: RuleLevel, ruleIds: string[]): Promise<LifecycleRule[]> {
        return request('/api/v1/content-lifecycle/rules/order', { method: 'PUT', body: JSON.stringify({ level, rule_ids: ruleIds }) });
      },
      preview(body: PreviewRequest): Promise<LifecycleRulePreview> {
        // A preview only reads, so it leaves in-flight metadata reads alone.
        return request('/api/v1/content-lifecycle/rules/preview', { method: 'POST', body: JSON.stringify(body), readOnly: true });
      },
      runs(ruleId: string, cursor?: string): Promise<LifecycleRunPage> {
        const params = new URLSearchParams({ limit: '20' });
        if (cursor) params.set('cursor', cursor);
        return request(`/api/v1/content-lifecycle/rules/${encodeURIComponent(ruleId)}/runs?${params}`);
      },
      runItems(runId: string, cursor?: string): Promise<LifecycleRunItemPage> {
        const params = new URLSearchParams({ limit: '50' });
        if (cursor) params.set('cursor', cursor);
        return request(`/api/v1/content-lifecycle/runs/${encodeURIComponent(runId)}/items?${params}`);
      },
    },
    storage: {
      summary(scope: StorageScope): Promise<StorageSummary> {
        return request(`/api/v1/library/storage/summary?${new URLSearchParams({ scope })}`);
      },
      breakdown(scope: StorageScope, dimension: StorageDimension): Promise<StorageBreakdown> {
        return request(`/api/v1/library/storage/breakdown?${new URLSearchParams({ scope, dimension })}`);
      },
      lineages(scope: StorageScope, order: StorageLineageOrder, limit = 10): Promise<StorageLineages> {
        return request(`/api/v1/library/storage/lineages?${new URLSearchParams({ scope, order, limit: String(limit) })}`);
      },
      growth(scope: StorageScope, days = 30): Promise<StorageGrowth> {
        return request(`/api/v1/library/storage/growth?${new URLSearchParams({ scope, days: String(days) })}`);
      },
    },
  },
  auth: {
    bootstrapStatus(): Promise<BootstrapStatusResponse> {
      return request<BootstrapStatusResponse>('/api/bootstrap-status', { auth: false });
    },

    me(): Promise<UserSummary> {
      return request<UserSummary>('/api/auth/me');
    },

    changePassword(payload: { current_password: string; new_password: string }): Promise<{ ok: boolean }> {
      return request<{ ok: boolean }>('/api/auth/change-password', {
        method: 'POST',
        body: JSON.stringify(payload)
      });
    },

    listApiKeys(): Promise<ApiKeyMetadata[]> {
      return request<ApiKeyMetadata[]>('/api/v1/auth/api-keys');
    },

    createApiKey(payload: { name: string; expires_in_days?: number | null }): Promise<ApiKeyCreateResponse> {
      return request<ApiKeyCreateResponse>('/api/v1/auth/api-keys', {
        method: 'POST',
        body: JSON.stringify(payload)
      });
    },

    revokeApiKey(keyId: string): Promise<{ ok: boolean }> {
      return request<{ ok: boolean }>(`/api/v1/auth/api-keys/${keyId}`, { method: 'DELETE' });
    },

    exchangeToken(target: 'intaris' | 'mnemory'): Promise<ExchangeTokenResponse> {
      return request<ExchangeTokenResponse>(`/api/v1/auth/exchange-token${encodeQuery({ target })}`, {
        method: 'POST'
      });
    },

    /** `avatar_image_id: null` removes the avatar; omit it to keep the current one. */
    updateProfile(payload: { name?: string | null; avatar_image_id?: string | null }): Promise<UserSummary> {
      return request<UserSummary>('/api/auth/me', {
        method: 'PATCH',
        body: JSON.stringify(payload)
      });
    }
  },

  users: {
    list(includeDisabled = false): Promise<CursorPage<UserDetail>> {
      return request<CursorPage<UserDetail>>(`/api/v1/admin/users${encodeQuery({ include_disabled: includeDisabled })}`);
    },

    detail(email: string): Promise<UserDetail> {
      return request<UserDetail>(`/api/v1/admin/users/${encodeURIComponent(email)}`);
    },

    create(payload: UserCreatePayload): Promise<UserDetail> {
      return request<UserDetail>('/api/v1/admin/users', {
        method: 'POST',
        body: JSON.stringify(payload)
      });
    },

    update(email: string, payload: UserUpdatePayload): Promise<UserDetail> {
      return request<UserDetail>(`/api/v1/admin/users/${encodeURIComponent(email)}`, {
        method: 'PATCH',
        body: JSON.stringify(payload)
      });
    },

    disable(email: string): Promise<UserDetail> {
      return request<UserDetail>(`/api/v1/admin/users/${encodeURIComponent(email)}/disable`, {
        method: 'POST'
      });
    },

    enable(email: string): Promise<UserDetail> {
      return request<UserDetail>(`/api/v1/admin/users/${encodeURIComponent(email)}/enable`, {
        method: 'POST'
      });
    },

    /** Permanently delete a disabled user's data; 409 `user_data_shared` lists what blocks it. */
    deleteData(email: string): Promise<UserDataDeleteResult> {
      return request<UserDataDeleteResult>(`/api/v1/admin/users/${encodeURIComponent(email)}${encodeQuery({ confirm: true })}`, {
        method: 'DELETE'
      });
    }
  },

  system: {
    onboarding(): Promise<{ status: 'pending' | 'completed' | 'dismissed' }> {
      return request('/api/v1/onboarding');
    },
    finishOnboarding(status: 'completed' | 'dismissed'): Promise<{ status: 'completed' | 'dismissed' }> {
      return request('/api/v1/onboarding', { method: 'PUT', body: JSON.stringify({ status }) });
    },
    bootstrapStatus(): Promise<BootstrapStatusResponse> {
      return request<BootstrapStatusResponse>('/api/bootstrap-status', { auth: false });
    },

    health(): Promise<HealthResponse> {
      return request<HealthResponse>('/api/health', { auth: false });
    },

    providers(): Promise<Record<string, unknown>> {
      return request<Record<string, unknown>>('/api/health/providers', { auth: false });
    },

    diagnostics(): Promise<SystemDiagnostics> {
      return request<SystemDiagnostics>('/api/v1/system/diagnostics', { coalesceMetadata: true });
    }
  },

  dashboard: {
    navigationSummary(): Promise<import('$lib/types/api').NavigationSummary> {
      // Its only caller queues a trailing read on every change it reflects;
      // restarting the request on each push would only repeat it.
      return request<import('$lib/types/api').NavigationSummary>('/api/v1/dashboard/navigation-summary', {
        timeoutMs: UI_LOAD_REQUEST_TIMEOUT_MS, coalesceMetadata: true, invalidationOwner: 'refresh',
      });
    },
    issues(): Promise<DashboardIssuesResponse> {
      return request<DashboardIssuesResponse>('/api/v1/dashboard/issues', {
        timeoutMs: UI_LOAD_REQUEST_TIMEOUT_MS, coalesceMetadata: true
      });
    },

    dismissScheduleIssue(scheduleId: string, incidentToken: string): Promise<{ ok: boolean }> {
      return request<{ ok: boolean }>(
        `/api/v1/dashboard/issues/schedules/${encodeURIComponent(scheduleId)}/dismiss`,
        {
          method: 'POST',
          body: JSON.stringify({ incident_token: incidentToken })
        }
      );
    }
  },

  search: {
    palette(query: string, cursor: string | null, signal: AbortSignal, types?: readonly EntityKind[]): Promise<PalettePage> {
      const params = new URLSearchParams({ q: query, limit: '24' });
      for (const type of types ?? []) params.append('types', type);
      if (cursor) params.set('cursor', cursor);
      return request(`/api/v1/search/palette?${params}`, { signal, timeoutMs: 20_000 });
    },
    health(): Promise<SearchHealth> {
      return request<SearchHealth>('/api/v1/search/health');
    },

    conversations(payload: {
      q: string;
      filters?: {
        agent_id?: string | null;
        agent_ids?: string[] | null;
        project_id?: string | null;
        status?: 'active' | 'starred' | 'archived' | 'all' | 'task';
        context_type?: string | null;
        context_types?: string[] | null;
        from_ts?: string | null;
        to_ts?: string | null;
      };
      kinds?: SearchKind[] | null;
      mode?: SearchMode;
      limit?: number;
      cursor?: string | null;
    }): Promise<ConversationSearchResponse> {
      return request<ConversationSearchResponse>('/api/v1/search/conversations', {
        method: 'POST',
        body: JSON.stringify(payload)
      });
    },

    conversation(conversationId: string, payload: {
      q: string;
      kinds?: SearchKind[] | null;
      mode?: SearchMode;
      limit?: number;
      cursor?: string | null;
    }): Promise<ConversationFlatSearchResponse> {
      return request<ConversationFlatSearchResponse>(`/api/v1/search/conversation/${encodeURIComponent(conversationId)}`, {
        method: 'POST',
        body: JSON.stringify(payload)
      });
    }
  },

  conversations: {
    linkHandoff(conversationId: string, payload: {
      source_session_id: string; source_event_seq: number; recipient_conversation_id: string;
    }): Promise<{ ok: boolean }> {
      return request(`/api/v1/conversations/${encodeURIComponent(conversationId)}/handoff-links`, {
        method: 'POST', body: JSON.stringify(payload),
      });
    },
    backgroundCommand(
      conversationId: string,
      shellId: string,
      options: { signal?: AbortSignal } = {},
    ): Promise<import('$lib/types/api').BackgroundCommandDetail> {
      return request(`/api/v1/conversations/${encodeURIComponent(conversationId)}/background-commands/${encodeURIComponent(shellId)}`, {
        timeoutMs: UI_LOAD_REQUEST_TIMEOUT_MS, signal: options.signal
      });
    },
    backgroundWorkAction(
      conversationId: string,
      kind: import('$lib/types/api').BackgroundWorkKind,
      workId: string,
      action: import('$lib/types/api').BackgroundWorkAction,
    ): Promise<import('$lib/types/api').BackgroundWorkActionResult> {
      return request(
        `/api/v1/conversations/${encodeURIComponent(conversationId)}/background-work/${encodeURIComponent(kind)}/${encodeURIComponent(workId)}/${encodeURIComponent(action)}`,
        { method: 'POST' },
      );
    },
    getQueue(conversationId: string): Promise<QueuedMessagesResponse> {
      return request<QueuedMessagesResponse>(`/api/v1/conversations/${conversationId}/queue`, {
        timeoutMs: UI_LOAD_REQUEST_TIMEOUT_MS
      });
    },

    list(
      cursor: string | null = null,
      filters: { contextType?: string | null; contextTypes?: string[] | null; agentId?: string | null; agentIds?: string[] | null; projectId?: string | null; status?: string | null; includeShared?: boolean; includeAgentDirect?: boolean | null; includeAttentionActions?: boolean | null; query?: string | null; limit?: number } = {},
      options: { signal?: AbortSignal } = {}
    ): Promise<CursorPage<Conversation>> {
      return request<CursorPage<Conversation>>(
        `/api/v1/conversations${encodeQuery({
          cursor,
          limit: filters.limit ?? 50,
          context_type: filters.contextType,
          context_types: filters.contextTypes ?? undefined,
          agent_id: filters.agentId,
          agent_ids: filters.agentIds ?? undefined,
          project_id: filters.projectId,
          status: filters.status,
          include_agent_direct: filters.includeAgentDirect,
          include_shared: filters.includeShared,
          include_attention_actions: filters.includeAttentionActions,
          q: filters.query
        })}`,
        { timeoutMs: UI_LOAD_REQUEST_TIMEOUT_MS, signal: options.signal, coalesceMetadata: true }
      );
    },

    async listAll(
      filters: { contextType?: string | null; contextTypes?: string[] | null; agentId?: string | null; agentIds?: string[] | null; status?: string | null; includeAgentDirect?: boolean | null } = {}
    ): Promise<Conversation[]> {
      return collectCursorPages((cursor) => this.list(cursor, filters));
    },

    waiting(
      filters: { contextType?: string | null; contextTypes?: string[] | null; agentId?: string | null; agentIds?: string[] | null; projectId?: string | null; query?: string | null } = {},
      options: { signal?: AbortSignal; activity?: WaitingActivity; scope?: string } = {},
    ): Promise<Conversation[]> {
      return loadCompleteWaiting((cursor) => request<import('$lib/types/api').WaitingConversationPage>(
        `/api/v1/conversations/waiting${encodeQuery({
          cursor, limit: 100,
          context_type: filters.contextType,
          context_types: filters.contextTypes ?? undefined,
          agent_id: filters.agentId,
          agent_ids: filters.agentIds ?? undefined,
          project_id: filters.projectId ?? undefined,
          q: filters.query,
        })}`,
        { timeoutMs: UI_LOAD_REQUEST_TIMEOUT_MS, signal: options.signal },
      ), options.activity, options.scope);
    },

    async sidebar(
      cursor: string | null = null,
      filters: { contextType?: string | null; contextTypes?: string[] | null; agentId?: string | null; agentIds?: string[] | null; projectId?: string | null; status?: string | null; includeShared?: boolean } = {},
      options: {
        changedSince?: string | null; sidebarRevision?: string | null; signal?: AbortSignal;
        invalidationOwner?: MetadataInvalidationOwner;
      } = {}
    ): Promise<SidebarProjection> {
      const projection = await request<SidebarProjection>(
        `/api/v1/conversations/sidebar${encodeQuery({
          cursor,
          limit: 50,
          changed_since: options.changedSince,
          sidebar_revision: options.sidebarRevision,
          include_shared: filters.includeShared ?? true,
          context_type: filters.contextType,
          context_types: filters.contextTypes ?? undefined,
          agent_id: filters.agentId,
          agent_ids: filters.agentIds ?? undefined,
          project_id: filters.projectId ?? undefined,
          status: filters.status
        })}`,
        {
          timeoutMs: UI_LOAD_REQUEST_TIMEOUT_MS, signal: options.signal, coalesceMetadata: true,
          invalidationOwner: options.invalidationOwner,
        }
      );
      return projection.background_work
        ? { ...projection, background_work: withBackgroundWorkActions(projection.background_work) }
        : projection;
    },

    async backgroundWork(options: { includeAgentDirect?: boolean; signal?: AbortSignal } = {}): Promise<import('$lib/types/api').BackgroundWorkRead> {
      const read = await request<import('$lib/types/api').BackgroundWorkRead>(
        `/api/v1/conversations/background-work${encodeQuery({
          include_agent_direct: options.includeAgentDirect ?? false,
        })}`,
        // Callers queue a trailing read on Work invalidations, which arrive
        // several times per second; restarting each request would repeat it.
        { timeoutMs: UI_LOAD_REQUEST_TIMEOUT_MS, signal: options.signal, coalesceMetadata: true, invalidationOwner: 'refresh' },
      );
      return { ...read, background_work: withBackgroundWorkActions(read.background_work) };
    },

    contextTypes(params: { status?: string | null } = {}): Promise<string[]> {
      return request<string[]>(
        `/api/v1/conversations/context-types${encodeQuery({
          status: params.status
        })}`,
        { timeoutMs: UI_LOAD_REQUEST_TIMEOUT_MS }
      );
    },

    agentDirect(params: { agentId?: string | null; agentIds?: string[] | null; status?: string | null } = {}): Promise<AgentDirectChat[]> {
      return request<AgentDirectChat[]>(
        `/api/v1/conversations/agent-direct${encodeQuery({
          agent_id: params.agentId,
          agent_ids: params.agentIds ?? undefined,
          status: params.status
        })}`,
        { timeoutMs: UI_LOAD_REQUEST_TIMEOUT_MS }
      );
    },

    create(payload: {
      agent_id: string;
      agent_profile_id?: string | null;
      agent_profile_mode?: 'auto' | 'default' | null;
      title?: string | null;
      context?: Record<string, unknown>;
      project_id?: string | null;
      visibility?: ResourceVisibility | null;
    }): Promise<Conversation> {
      return request<Conversation>('/api/v1/conversations', {
        method: 'POST',
        body: JSON.stringify(payload)
      });
    },

    detail(
      conversationId: string,
      options: { includeState?: boolean; includeAttentionActions?: boolean } = {}
    ): Promise<Conversation> {
      return request<Conversation>(`/api/v1/conversations/${conversationId}${encodeQuery({
        include_state: options.includeState,
        include_attention_actions: options.includeAttentionActions
      })}`, {
        // Every open surface that shows a conversation reads it on the same
        // realtime hint; concurrent reads share one request.
        timeoutMs: UI_LOAD_REQUEST_TIMEOUT_MS, coalesceMetadata: true
      });
    },

    rememberOpened(conversationId: string): Promise<Conversation> {
      return request<Conversation>(`/api/v1/conversations/${conversationId}/opened`, {
        method: 'POST'
      });
    },

    titleSuggestion(conversationId: string): Promise<ConversationTitleSuggestion> {
      return request<ConversationTitleSuggestion>(`/api/v1/conversations/${conversationId}/title-suggestion`, {
        timeoutMs: UI_LOAD_REQUEST_TIMEOUT_MS
      });
    },

    slashCommandSuggestions(
      conversationId: string,
      input: string,
      limit = 12,
      options: { signal?: AbortSignal } = {},
    ): Promise<SlashCommandSuggestionsResponse> {
      return request<SlashCommandSuggestionsResponse>(
        `/api/v1/conversations/${conversationId}/slash-command-suggestions${encodeQuery({ input, limit })}`,
        { signal: options.signal },
      );
    },

    update(conversationId: string, payload: Record<string, unknown>): Promise<Conversation> {
      return request<Conversation>(`/api/v1/conversations/${conversationId}`, {
        method: 'PATCH',
        body: JSON.stringify(payload)
      });
    },

    remove(conversationId: string): Promise<{ ok: boolean }> {
      return request<{ ok: boolean }>(`/api/v1/conversations/${conversationId}`, { method: 'DELETE' });
    },

    purge(conversationId: string): Promise<{ ok: boolean; intaris_cascade: boolean; warning?: string }> {
      return request<{ ok: boolean; intaris_cascade: boolean; warning?: string }>(
        `/api/v1/conversations/${conversationId}/purge`,
        { method: 'DELETE' }
      );
    },

    sessions(
      conversationId: string,
      params: { rootOnly?: boolean; activeOnly?: boolean; limit?: number; order?: 'asc' | 'desc' } = {}
    ): Promise<Session[]> {
      return request<Session[]>(`/api/v1/conversations/${conversationId}/sessions${encodeQuery({
        root_only: params.rootOnly,
        active_only: params.activeOnly,
        limit: params.limit,
        order: params.order
      })}`, { timeoutMs: UI_LOAD_REQUEST_TIMEOUT_MS });
    },

    delegations(conversationId: string): Promise<Session[]> {
      return request<Session[]>(`/api/v1/conversations/${conversationId}/delegations`, {
        timeoutMs: UI_LOAD_REQUEST_TIMEOUT_MS
      });
    },

    resolve(payload: {
      agent_id: string;
      agent_profile_id?: string | null;
      agent_profile_mode?: 'auto' | 'default' | null;
      context_type?: string;
      scope?: 'latest' | 'agent_direct';
    }): Promise<Conversation> {
      return request<Conversation>('/api/v1/conversations/resolve', {
        method: 'POST',
        body: JSON.stringify(payload)
      });
    },

    open(payload: ConversationOpenRequest): Promise<Conversation> {
      return request<Conversation>('/api/v1/conversations/open', {
        method: 'POST',
        body: JSON.stringify(payload),
        timeoutMs: UI_LOAD_REQUEST_TIMEOUT_MS
      });
    },

    markRead(conversationId: string): Promise<{ ok: boolean }> {
      if (!hostAllowsObservation()) return Promise.resolve({ ok: false });
      return request<{ ok: boolean }>(`/api/v1/conversations/${conversationId}/read`, {
        method: 'POST'
      });
    },

    managedAction(
      conversationId: string,
      action: 'send' | 'wait' | 'interrupt' | 'stop' | 'retry' | 'fork' | 'close' | 'take-control',
      payload: { message?: string | null; reason?: string | null; instruction?: string | null; wait?: boolean } = {}
    ): Promise<ManagedConversationActionResponse> {
      return request<ManagedConversationActionResponse>(`/api/v1/conversations/${conversationId}/managed/${action}`, {
        method: 'POST',
        body: JSON.stringify(payload)
      });
    }
  },

  agents: {
    memoryBackends(): Promise<{ items: MemoryBackendDescriptor[] }> {
      return request<{ items: MemoryBackendDescriptor[] }>('/api/v1/agents/memory-backends');
    },

    list(
      cursor: string | null = null,
      params?: { agent_type?: string; include_hidden?: boolean; include_system?: boolean; include_disabled?: boolean; include_contacts?: boolean }
    ): Promise<CursorPage<Agent>> {
      return request<CursorPage<Agent>>(
        `/api/v1/agents${encodeQuery({ cursor, limit: 100, ...params })}`,
        { timeoutMs: UI_LOAD_REQUEST_TIMEOUT_MS, coalesceMetadata: true }
      );
    },

    async listAll(
      params?: { agent_type?: string; include_hidden?: boolean; include_system?: boolean; include_disabled?: boolean; include_contacts?: boolean }
    ): Promise<Agent[]> {
      return collectCursorPages((cursor) => this.list(cursor, params));
    },

    detail(agentId: string): Promise<Agent> {
      return request<Agent>(`/api/v1/agents/${agentId}`);
    },

    create(payload: Record<string, unknown>): Promise<Agent> {
      return request<Agent>('/api/v1/agents', {
        method: 'POST',
        body: JSON.stringify(payload)
      });
    },

    update(agentId: string, payload: Record<string, unknown>): Promise<Agent> {
      return request<Agent>(`/api/v1/agents/${agentId}`, {
        method: 'PUT',
        body: JSON.stringify(payload)
      });
    },

    duplicate(agentId: string): Promise<Agent> {
      return request<Agent>(`/api/v1/agents/${agentId}/duplicate`, { method: 'POST' });
    },

    resetOverrides(agentId: string): Promise<{ ok: boolean }> {
      return request<{ ok: boolean }>(`/api/v1/agents/${agentId}/reset-overrides`, { method: 'POST' });
    },

    disableSystem(agentId: string): Promise<Agent> {
      return request<Agent>(`/api/v1/agents/${agentId}/disable`, { method: 'POST' });
    },

    enableSystem(agentId: string): Promise<Agent> {
      return request<Agent>(`/api/v1/agents/${agentId}/enable`, { method: 'POST' });
    },

    archive(agentId: string): Promise<{ ok: boolean }> {
      return request<{ ok: boolean }>(`/api/v1/agents/${agentId}`, { method: 'DELETE' });
    },

    activate(agentId: string): Promise<Agent> {
      return request<Agent>(`/api/v1/agents/${agentId}/activate`, { method: 'POST' });
    },

    suspend(agentId: string): Promise<Agent> {
      return request<Agent>(`/api/v1/agents/${agentId}/suspend`, { method: 'POST' });
    },

    syncPersonality(agentId: string): Promise<{ ok: boolean }> {
      return request<{ ok: boolean }>(`/api/v1/agents/${agentId}/sync-personality`, { method: 'POST' });
    },

    tools(agentId: string): Promise<ToolDefinitionSummary[]> {
      return request<ToolDefinitionSummary[]>(`/api/v1/agents/${agentId}/tools`);
    },

    effectiveTools(agentId: string): Promise<EffectiveToolsResponse> {
      return request<EffectiveToolsResponse>(`/api/v1/agents/${agentId}/effective-tools`);
    },

    previewEffectiveTools(
      payload: EffectiveToolsPreviewRequest,
      options: { signal?: AbortSignal } = {}
    ): Promise<EffectiveToolsResponse> {
      return request<EffectiveToolsResponse>(`/api/v1/agents/effective-tools/preview`, {
        method: 'POST',
        body: JSON.stringify(payload),
        signal: options.signal
      });
    },

    listBindings(agentId: string): Promise<string[]> {
      return request<string[]>(`/api/v1/agents/${agentId}/bindings`);
    },

    skillUsage(agentId: string): Promise<AgentSkillUsage[]> {
      return request<AgentSkillUsage[]>(`/api/v1/agents/${encodeURIComponent(agentId)}/skill-usage`);
    },

    replaceBindings(agentId: string, secondaryAgentIds: string[]): Promise<{ ok: boolean }> {
      return request<{ ok: boolean }>(`/api/v1/agents/${agentId}/bindings`, {
        method: 'PUT',
        body: JSON.stringify(secondaryAgentIds)
      });
    },

    listShares(agentId: string): Promise<AgentGrant[]> {
      return request<AgentGrant[]>(`/api/v1/agents/${agentId}/shares`);
    },

    myShare(agentId: string): Promise<AgentGrant> {
      return request<AgentGrant>(`/api/v1/agents/${agentId}/my-share`);
    },

    updateMyShare(agentId: string, payload: { execution?: Record<string, unknown> | null }): Promise<AgentGrant> {
      return request<AgentGrant>(`/api/v1/agents/${agentId}/my-share`, {
        method: 'PATCH',
        body: JSON.stringify(payload)
      });
    },

    createShare(
      agentId: string,
      payload: { grantee_email: string; executor_scope: 'owner_executor' | 'grantee_executor'; note?: string | null }
    ): Promise<AgentGrant> {
      return request<AgentGrant>(`/api/v1/agents/${agentId}/shares`, {
        method: 'POST',
        body: JSON.stringify(payload)
      });
    },

    updateShare(
      agentId: string,
      grantId: string,
      payload: { executor_scope?: 'owner_executor' | 'grantee_executor'; note?: string | null }
    ): Promise<AgentGrant> {
      return request<AgentGrant>(`/api/v1/agents/${agentId}/shares/${grantId}`, {
        method: 'PATCH',
        body: JSON.stringify(payload)
      });
    },

    revokeShare(agentId: string, grantId: string): Promise<{ ok: boolean }> {
      return request<{ ok: boolean }>(`/api/v1/agents/${agentId}/shares/${grantId}`, { method: 'DELETE' });
    },

    generateField(field: string, currentValue: string, context: Record<string, string>): Promise<{ value: string }> {
      return request<{ value: string }>('/api/v1/agents/generate-field', {
        method: 'POST',
        body: JSON.stringify({ field, current_value: currentValue, context })
      });
    },

    contextWindowPreview(payload: ContextWindowPreviewRequest): Promise<ContextWindowPreview> {
      return request<ContextWindowPreview>('/api/v1/agents/context-window-preview', {
        method: 'POST',
        body: JSON.stringify(payload)
      });
    }
  },

  videos: {
    policy: () => request<VideoPolicy>('/api/v1/videos/policy'),
    savePolicy: (policy: VideoPolicy) => request<VideoPolicy>('/api/v1/videos/policy', {
      method: 'PUT', body: JSON.stringify(policy)
    }),
    list: (conversationId: string) => request<VideoJob[]>(
      `/api/v1/videos/jobs?conversation_id=${encodeURIComponent(conversationId)}`
    ),
    cancel: (job: VideoJob) => request<VideoJob>(`/api/v1/videos/jobs/${encodeURIComponent(job.job_id)}/cancel`, {
      method: 'POST', body: JSON.stringify({ expected_version: job.version, idempotency_key: crypto.randomUUID() })
    }),
    recover: (job: VideoJob, action: string) => request<VideoJob>(`/api/v1/videos/jobs/${encodeURIComponent(job.job_id)}/recover`, {
      method: 'POST', body: JSON.stringify({ action, expected_version: job.version, idempotency_key: crypto.randomUUID() })
    })
  },
  images: {
    upload(file: File): Promise<{ image_id: string; url: string }> {
      const formData = new FormData();
      formData.append('file', file);
      return request<{ image_id: string; url: string }>('/api/v1/images/upload', {
        method: 'POST',
        body: formData,
        timeoutMs: DISABLE_API_REQUEST_TIMEOUT_MS
      });
    },

    generate(prompt: string, options?: { size?: string; quality?: string }): Promise<{ image_id: string; url: string; prompt_used: string }> {
      return request<{ image_id: string; url: string; prompt_used: string }>('/api/v1/images/generate', {
        method: 'POST',
        body: JSON.stringify({ prompt, ...options }),
        timeoutMs: DISABLE_API_REQUEST_TIMEOUT_MS
      });
    },

    generatePrompt(details: { name: string; description?: string; personality?: Record<string, unknown> }): Promise<{ prompt: string }> {
      return request<{ prompt: string }>('/api/v1/images/generate-prompt', {
        method: 'POST',
        body: JSON.stringify(details)
      });
    }
  },

  artifacts: {
    upload(file: File, purpose = 'chat_input'): Promise<AttachmentRef> {
      const form = new FormData();
      form.set('file', file);
      form.set('purpose', purpose);
      return request<AttachmentRef>('/api/v1/artifacts/upload', {
        method: 'POST',
        body: form,
        timeoutMs: DISABLE_API_REQUEST_TIMEOUT_MS
      });
    },

    uploadLimits(): Promise<AttachmentUploadLimits> {
      return request<AttachmentUploadLimits>('/api/v1/artifacts/upload/limits');
    },

    signedUrl(artifactId: string, ttlSeconds = 3600, mode: 'download' | 'view' = 'download', signal?: AbortSignal): Promise<{ artifact_id: string; url: string; mode?: string; expires_at: string | null }> {
      return request<{ artifact_id: string; url: string; mode?: string; expires_at: string | null }>(`/api/v1/artifacts/${encodeURIComponent(artifactId)}/signed-url${encodeQuery({ ttl_seconds: ttlSeconds, mode: mode === 'download' ? undefined : mode })}`, { signal });
    },

    revisions(artifactId: string): Promise<ArtifactRevisions> {
      return request<ArtifactRevisions>(
        `/api/v1/artifacts/${encodeURIComponent(artifactId)}/revisions`
      );
    },

    textPreview(artifactId: string): Promise<import('$lib/types/api').ArtifactTextPreview> {
      return request(`/api/v1/artifacts/${artifactId}/text-preview`);
    }
  },

  deliverables: {
    get(deliverableId: string, options: { accessorConversationId?: string } = {}): Promise<Deliverable> {
      const query = options.accessorConversationId
        ? `?accessor_conversation_id=${encodeURIComponent(options.accessorConversationId)}`
        : '';
      return request<Deliverable>(`/api/v1/deliverables/${encodeURIComponent(deliverableId)}${query}`);
    },

    revisions(deliverableId: string): Promise<DeliverableRevisions> {
      return request<DeliverableRevisions>(
        `/api/v1/deliverables/${encodeURIComponent(deliverableId)}/revisions`
      );
    },

    getForStepRun(stepRunId: string, deliverableId: string): Promise<Deliverable> {
      return request<Deliverable>(
        `/api/v1/step-runs/${encodeURIComponent(stepRunId)}/deliverables/${encodeURIComponent(deliverableId)}`
      );
    },

    shareLink(deliverableId: string, options?: import('$lib/types/api').DeliverableShareOptions): Promise<DeliverableShareLink> {
      return request<DeliverableShareLink>(
        `/api/v1/deliverables/${encodeURIComponent(deliverableId)}/share-link`,
        { method: 'POST', ...(options ? { body: JSON.stringify(options) } : {}) }
      );
    }
  },

  knowledgebases: {
    health(): Promise<KnowledgebaseHealth> {
      return request<KnowledgebaseHealth>('/api/v1/knowledgebases/health');
    },

    capabilities(): Promise<KnowledgebaseCapabilities> {
      return request<KnowledgebaseCapabilities>('/api/v1/knowledgebases/capabilities');
    },

    list(): Promise<KnowledgebaseModel[]> {
      return request<KnowledgebaseModel[]>('/api/v1/knowledgebases/');
    },

    get(knowledgebaseId: string): Promise<KnowledgebaseModel> {
      return request<KnowledgebaseModel>(`/api/v1/knowledgebases/${encodeURIComponent(knowledgebaseId)}`);
    },

    create(payload: KnowledgebaseCreateRequest): Promise<KnowledgebaseModel> {
      return request<KnowledgebaseModel>('/api/v1/knowledgebases/', {
        method: 'POST',
        body: JSON.stringify(payload)
      });
    },

    update(knowledgebaseId: string, payload: KnowledgebaseUpdateRequest): Promise<KnowledgebaseModel> {
      return request<KnowledgebaseModel>(`/api/v1/knowledgebases/${encodeURIComponent(knowledgebaseId)}`, {
        method: 'PATCH',
        body: JSON.stringify(payload)
      });
    },

    remove(knowledgebaseId: string): Promise<{ deleted: boolean }> {
      return request<{ deleted: boolean }>(`/api/v1/knowledgebases/${encodeURIComponent(knowledgebaseId)}`, {
        method: 'DELETE'
      });
    },

    shares(knowledgebaseId: string): Promise<KnowledgebaseShareModel[]> {
      return request<KnowledgebaseShareModel[]>(
        `/api/v1/knowledgebases/${encodeURIComponent(knowledgebaseId)}/shares`
      );
    },

    shareCandidates(
      knowledgebaseId: string,
      query: string,
      options: { signal?: AbortSignal } = {}
    ): Promise<KnowledgebaseShareCandidate[]> {
      return request<KnowledgebaseShareCandidate[]>(
        `/api/v1/knowledgebases/${encodeURIComponent(knowledgebaseId)}/shares/candidates${encodeQuery({ q: query })}`,
        { signal: options.signal }
      );
    },

    grantShare(knowledgebaseId: string, payload: KnowledgebaseShareRequest): Promise<KnowledgebaseShareModel> {
      return request<KnowledgebaseShareModel>(
        `/api/v1/knowledgebases/${encodeURIComponent(knowledgebaseId)}/shares`,
        { method: 'PUT', body: JSON.stringify(payload) }
      );
    },

    revokeShare(knowledgebaseId: string, userEmail: string): Promise<{ revoked: boolean }> {
      return request<{ revoked: boolean }>(
        `/api/v1/knowledgebases/${encodeURIComponent(knowledgebaseId)}/shares/${encodeURIComponent(userEmail)}`,
        { method: 'DELETE' }
      );
    },

    diagnostics(knowledgebaseId: string): Promise<KnowledgebaseDiagnostics> {
      return request<KnowledgebaseDiagnostics>(
        `/api/v1/knowledgebases/${encodeURIComponent(knowledgebaseId)}/diagnostics`
      );
    },

    search(
      knowledgebaseId: string,
      payload: KnowledgebaseSearchRequest,
      options: { signal?: AbortSignal } = {}
    ): Promise<KnowledgebaseSearchResponse> {
      return request<KnowledgebaseSearchResponse>(
        `/api/v1/knowledgebases/${encodeURIComponent(knowledgebaseId)}/search`,
        { method: 'POST', body: JSON.stringify(payload), signal: options.signal }
      );
    },

    ask(
      knowledgebaseId: string,
      payload: KnowledgebaseAskRequest,
      options: { signal?: AbortSignal } = {}
    ): Promise<KnowledgebaseAskResponse> {
      return request<KnowledgebaseAskResponse>(
        `/api/v1/knowledgebases/${encodeURIComponent(knowledgebaseId)}/ask`,
        { method: 'POST', body: JSON.stringify(payload), signal: options.signal, timeoutMs: 60_000 }
      );
    },

    sourceContext(
      knowledgebaseId: string,
      payload: KnowledgebaseSourceContextRequest
    ): Promise<KnowledgebaseSourceContextResponse> {
      return request<KnowledgebaseSourceContextResponse>(
        `/api/v1/knowledgebases/${encodeURIComponent(knowledgebaseId)}/source-context`,
        { method: 'POST', body: JSON.stringify(payload) }
      );
    },

    facets(
      knowledgebaseId: string,
      payload: KnowledgebaseFacetRequest,
      options: { signal?: AbortSignal } = {}
    ): Promise<KnowledgebaseFacetResponse> {
      return request<KnowledgebaseFacetResponse>(
        `/api/v1/knowledgebases/${encodeURIComponent(knowledgebaseId)}/facets`,
        { method: 'POST', body: JSON.stringify(payload), signal: options.signal }
      );
    },

    artifacts(knowledgebaseId: string): Promise<KnowledgebaseArtifactModel[]> {
      return request<KnowledgebaseArtifactModel[]>(
        `/api/v1/knowledgebases/${encodeURIComponent(knowledgebaseId)}/artifacts`
      );
    },

    attachArtifact(
      knowledgebaseId: string,
      payload: KnowledgebaseAttachRequest
    ): Promise<KnowledgebaseArtifactModel> {
      return request<KnowledgebaseArtifactModel>(
        `/api/v1/knowledgebases/${encodeURIComponent(knowledgebaseId)}/artifacts`,
        { method: 'POST', body: JSON.stringify(payload) }
      );
    },

    detachArtifact(knowledgebaseId: string, artifactId: string): Promise<KnowledgebaseArtifactModel> {
      return request<KnowledgebaseArtifactModel>(
        `/api/v1/knowledgebases/${encodeURIComponent(knowledgebaseId)}/artifacts/${encodeURIComponent(artifactId)}`,
        { method: 'DELETE' }
      );
    },

    reindexArtifact(knowledgebaseId: string, artifactId: string): Promise<KnowledgebaseIndexJobModel> {
      return request<KnowledgebaseIndexJobModel>(
        `/api/v1/knowledgebases/${encodeURIComponent(knowledgebaseId)}/artifacts/${encodeURIComponent(artifactId)}/reindex`,
        { method: 'POST' }
      );
    },

    reindexAll(knowledgebaseId: string): Promise<KnowledgebaseIndexJobModel[]> {
      return request<KnowledgebaseIndexJobModel[]>(
        `/api/v1/knowledgebases/${encodeURIComponent(knowledgebaseId)}/reindex`,
        { method: 'POST' }
      );
    },

    jobs(knowledgebaseId: string): Promise<KnowledgebaseIndexJobModel[]> {
      return request<KnowledgebaseIndexJobModel[]>(
        `/api/v1/knowledgebases/${encodeURIComponent(knowledgebaseId)}/jobs`
      );
    },

    retryJob(knowledgebaseId: string, jobId: string): Promise<KnowledgebaseIndexJobModel> {
      return request<KnowledgebaseIndexJobModel>(
        `/api/v1/knowledgebases/${encodeURIComponent(knowledgebaseId)}/jobs/${encodeURIComponent(jobId)}/retry`,
        { method: 'POST' }
      );
    },

    cancelJob(knowledgebaseId: string, jobId: string): Promise<KnowledgebaseIndexJobModel> {
      return request<KnowledgebaseIndexJobModel>(
        `/api/v1/knowledgebases/${encodeURIComponent(knowledgebaseId)}/jobs/${encodeURIComponent(jobId)}/cancel`,
        { method: 'POST' }
      );
    },

    agentAssignments(knowledgebaseId: string): Promise<string[]> {
      return request<string[]>(`/api/v1/knowledgebases/${encodeURIComponent(knowledgebaseId)}/agents`);
    },

    assignAgent(knowledgebaseId: string, agentId: string): Promise<{ assigned: boolean }> {
      return request<{ assigned: boolean }>(
        `/api/v1/knowledgebases/${encodeURIComponent(knowledgebaseId)}/agents/${encodeURIComponent(agentId)}`,
        { method: 'POST' }
      );
    },

    unassignAgent(knowledgebaseId: string, agentId: string): Promise<{ assigned: boolean }> {
      return request<{ assigned: boolean }>(
        `/api/v1/knowledgebases/${encodeURIComponent(knowledgebaseId)}/agents/${encodeURIComponent(agentId)}`,
        { method: 'DELETE' }
      );
    },

    documents: {
      upload(
        knowledgebaseId: string,
        files: File[],
        paths: string[],
        conflictPolicy: KnowledgebaseDocumentConflictPolicy,
        options: { signal?: AbortSignal } = {}
      ): Promise<KnowledgebaseDocumentUploadResponse> {
        const form = new FormData();
        files.forEach((file) => form.append('files[]', file, file.name));
        paths.forEach((path) => form.append('paths[]', path));
        form.set('conflict_policy', conflictPolicy);
        return request<KnowledgebaseDocumentUploadResponse>(
          `/api/v1/knowledgebases/${encodeURIComponent(knowledgebaseId)}/documents`,
          { method: 'POST', body: form, signal: options.signal, timeoutMs: DISABLE_API_REQUEST_TIMEOUT_MS }
        );
      },

      list(
        knowledgebaseId: string,
        params: { status?: string; query?: string; sort?: 'path' | 'updated_at'; direction?: 'asc' | 'desc'; cursor?: string; limit?: number } = {},
        options: { signal?: AbortSignal } = {}
      ): Promise<KnowledgebaseDocumentListResponse> {
        return request<KnowledgebaseDocumentListResponse>(
          `/api/v1/knowledgebases/${encodeURIComponent(knowledgebaseId)}/documents${encodeQuery(params)}`,
          { signal: options.signal }
        );
      },

      get(knowledgebaseId: string, kbArtifactId: string): Promise<KnowledgebaseDocumentDetail> {
        return request<KnowledgebaseDocumentDetail>(
          `/api/v1/knowledgebases/${encodeURIComponent(knowledgebaseId)}/documents/${encodeURIComponent(kbArtifactId)}`
        );
      },

      content(
        knowledgebaseId: string,
        kbArtifactId: string,
        contentMode: 'source' | 'extracted' = 'extracted',
        options: { signal?: AbortSignal } = {}
      ): Promise<KnowledgebaseDocumentContentResponse> {
        return request<KnowledgebaseDocumentContentResponse>(
          `/api/v1/knowledgebases/${encodeURIComponent(knowledgebaseId)}/documents/${encodeURIComponent(kbArtifactId)}/content${encodeQuery({ content_mode: contentMode })}`,
          { signal: options.signal }
        );
      }
    }
  },

  tools: {
    list(): Promise<ToolDefinitionSummary[]> {
      return request<ToolDefinitionSummary[]>('/api/v1/tools');
    },

    observedLocalMcpTools(): Promise<ToolDefinitionSummary[]> {
      return request<ToolDefinitionSummary[]>('/api/v1/tools/local-mcp/observed');
    },

    executorTools(): Promise<ToolDefinitionSummary[]> {
      return request<ToolDefinitionSummary[]>('/api/v1/tools/executor');
    },

    /** Builtin, executor, MCP and skill tools, unique by stable tool ID. */
    catalog(): Promise<ToolDefinitionSummary[]> {
      return request<ToolDefinitionSummary[]>('/api/v1/tools/catalog');
    },

    mcpServers(): Promise<MCPServer[]> {
      return request<MCPServer[]>('/api/v1/mcp/servers');
    },

    intarisMcpServers(): Promise<IntarisMCPServer[]> {
      return request<IntarisMCPServer[]>('/api/v1/intaris/mcp/servers');
    },

    intarisMcpTools(): Promise<ToolDefinitionSummary[]> {
      return request<ToolDefinitionSummary[]>('/api/v1/intaris/mcp/tools');
    },

    requeueClassification(payload: Record<string, unknown>): Promise<{ updated: number; status: string }> {
      return request<{ updated: number; status: string }>('/api/v1/tools/classification/requeue', {
        method: 'POST',
        body: JSON.stringify(payload)
      });
    },

    overrideClassification(payload: Record<string, unknown>): Promise<{ updated: number; status: string }> {
      return request<{ updated: number; status: string }>('/api/v1/tools/classification/override', {
        method: 'PUT',
        body: JSON.stringify(payload)
      });
    },

    resetClassificationOverride(payload: Record<string, unknown>): Promise<{ updated: number; status: string }> {
      return request<{ updated: number; status: string }>('/api/v1/tools/classification/reset-override', {
        method: 'POST',
        body: JSON.stringify(payload)
      });
    },

    testAgentMcp(agentId: string): Promise<MCPServerTestResponse> {
      return request<MCPServerTestResponse>(`/api/v1/agents/${agentId}/mcp/test`, {
        method: 'POST'
      });
    },

    // Global MCP server management
    listMcpServerConfigs(): Promise<MCPServerConfigResponse[]> {
      return request<MCPServerConfigResponse[]>('/api/v1/mcp-servers');
    },

    getMcpServerConfig(serverId: string): Promise<MCPServerConfigResponse> {
      return request<MCPServerConfigResponse>(`/api/v1/mcp-servers/${serverId}`);
    },

    createMcpServer(data: MCPServerCreateRequest): Promise<MCPServerConfigResponse> {
      return request<MCPServerConfigResponse>('/api/v1/mcp-servers', {
        method: 'POST',
        body: JSON.stringify(data)
      });
    },

    updateMcpServer(serverId: string, data: MCPServerUpdateRequest): Promise<MCPServerConfigResponse> {
      return request<MCPServerConfigResponse>(`/api/v1/mcp-servers/${serverId}`, {
        method: 'PUT',
        body: JSON.stringify(data)
      });
    },

    deleteMcpServer(serverId: string): Promise<void> {
      return request<void>(`/api/v1/mcp-servers/${serverId}`, { method: 'DELETE' });
    },

    getDeliverable(deliverableId: string): Promise<Deliverable> {
      return request<Deliverable>(`/api/v1/deliverables/${encodeURIComponent(deliverableId)}`);
    },

    startMcpOAuth(serverId: string): Promise<{
      authorization_url: string;
      transaction_id: string;
      expires_at: string;
      issuer?: string | null;
      authorization_server?: string | null;
      scopes?: string[];
      flow?: string;
      verification_uri?: string | null;
      verification_uri_complete?: string | null;
      user_code?: string | null;
      interval?: number | null;
      callback_mode?: string;
      oauth_executor_id?: string | null;
      oauth_executor_name?: string | null;
      redirect_uri?: string | null;
      instructions?: string | null;
    }> {
      return request(`/api/v1/mcp-servers/${serverId}/oauth/start`, {
        method: 'POST'
      });
    },

    mcpOAuthStatus(serverId: string): Promise<MCPOAuthStatus> {
      return request(`/api/v1/mcp-servers/${serverId}/oauth/status`);
    },

    completeMcpOAuth(serverId: string, callbackUrl: string): Promise<MCPOAuthStatus> {
      return request(`/api/v1/mcp-servers/${serverId}/oauth/complete`, {
        method: 'POST',
        body: JSON.stringify({ callback_url: callbackUrl })
      });
    },

    disconnectMcpOAuth(serverId: string): Promise<{ status: string }> {
      return request(`/api/v1/mcp-servers/${serverId}/oauth/disconnect`, {
        method: 'POST'
      });
    }
  },

  channels: {
    listTypes(): Promise<ChannelMeta[]> {
      return request<ChannelMeta[]>('/api/v1/channels/types');
    },

    getType(channelType: string): Promise<ChannelMeta> {
      return request<ChannelMeta>(`/api/v1/channels/types/${channelType}`);
    },

    listAccounts(): Promise<ChannelAccount[]> {
      return request<ChannelAccount[]>('/api/v1/channels/accounts');
    },

    createAccount(payload: Record<string, unknown>): Promise<{ account_id: string; channel_type: string; display_name: string; webhook_secret: string | null; created_at: string | null }> {
      return request<{ account_id: string; channel_type: string; display_name: string; webhook_secret: string | null; created_at: string | null }>('/api/v1/channels/accounts', {
        method: 'POST',
        body: JSON.stringify(payload)
      });
    },

    getAccount(accountId: string): Promise<ChannelAccount> {
      return request<ChannelAccount>(`/api/v1/channels/accounts/${accountId}`);
    },

    updateAccount(accountId: string, payload: Record<string, unknown>): Promise<ChannelAccount> {
      return request<ChannelAccount>(`/api/v1/channels/accounts/${accountId}`, {
        method: 'PATCH',
        body: JSON.stringify(payload)
      });
    },

    deleteAccount(accountId: string): Promise<{ deleted: boolean }> {
      return request<{ deleted: boolean }>(`/api/v1/channels/accounts/${accountId}`, {
        method: 'DELETE'
      });
    },

    startAccount(accountId: string): Promise<{ status: ChannelAccountStatus | string }> {
      return request<{ status: ChannelAccountStatus | string }>(`/api/v1/channels/accounts/${accountId}/start`, {
        method: 'POST'
      });
    },

    stopAccount(accountId: string): Promise<{ status: string }> {
      return request<{ status: string }>(`/api/v1/channels/accounts/${accountId}/stop`, {
        method: 'POST'
      });
    },

    getAccountStatus(accountId: string): Promise<ChannelAccountStatus> {
      return request<ChannelAccountStatus>(`/api/v1/channels/accounts/${accountId}/status`);
    },

    listContacts(): Promise<ChannelContact[]> {
      return request<ChannelContact[]>('/api/v1/channels/contacts');
    },

    createContact(payload: Record<string, unknown>): Promise<ChannelContact> {
      return request<ChannelContact>('/api/v1/channels/contacts', {
        method: 'POST',
        body: JSON.stringify(payload)
      });
    },

    listPairingRequests(): Promise<PairingRequest[]> {
      return request<PairingRequest[]>('/api/v1/channels/pairing-requests');
    },

    redeemPairingCode(code: string): Promise<PairingRequest> {
      return request<PairingRequest>('/api/v1/channels/pair', {
        method: 'POST',
        body: JSON.stringify({ code })
      });
    },

    rejectPairingRequest(requestId: string): Promise<{ rejected: boolean }> {
      return request<{ rejected: boolean }>(`/api/v1/channels/pairing-requests/${requestId}/reject`, {
        method: 'POST'
      });
    }
  },

  executor: {
    status(): Promise<ExecutorStatus> {
      return request<ExecutorStatus>('/api/v1/executor/status');
    },

    async list(): Promise<ExecutorConfig[]> {
      const executors = await request<ExecutorConfig[]>('/api/v1/executors');
      executors.forEach(rememberExecutorConfigVersion);
      return executors;
    },

    async get(executorId: string): Promise<ExecutorConfig> {
      return rememberExecutorConfigVersion(
        await request<ExecutorConfig>(`/api/v1/executors/${executorId}`)
      );
    },

    async create(data: ExecutorCreateRequest): Promise<ExecutorConfig> {
      return rememberExecutorConfigVersion(
        await request<ExecutorConfig>('/api/v1/executors', {
          method: 'POST',
          body: JSON.stringify(data)
        })
      );
    },

    async update(executorId: string, data: ExecutorUpdateRequest): Promise<ExecutorConfig> {
      const expectedConfigVersion =
        data.expected_config_version ??
        (data.config === undefined ? undefined : executorConfigVersions.get(executorId));
      return rememberExecutorConfigVersion(
        await request<ExecutorConfig>(`/api/v1/executors/${executorId}`, {
          method: 'PUT',
          body: JSON.stringify({
            ...data,
            expected_config_version: expectedConfigVersion
          })
        })
      );
    },

    async reconfigure(executorId: string): Promise<ExecutorConfig> {
      return rememberExecutorConfigVersion(
        await request<ExecutorConfig>(`/api/v1/executors/${encodeURIComponent(executorId)}/reconfigure`, {
          method: 'POST'
        })
      );
    },

    delete(executorId: string): Promise<void> {
      return request<void>(`/api/v1/executors/${executorId}`, { method: 'DELETE' });
    },

    generateToken(executorId: string): Promise<ExecutorTokenResponse> {
      return request<ExecutorTokenResponse>(`/api/v1/executors/${executorId}/token`, {
        method: 'POST'
      });
    }
  },

  localModels: {
    catalog(options: {
      source?: LocalModelCatalogSource;
      query?: string;
      cursor?: string;
      limit?: number;
      parameterRange?: string;
      downloadSizeRange?: string;
      quantization?: string;
      minContext?: number;
      includeUnknown?: boolean;
    } = {}): Promise<LocalModelCatalogResponse> {
      const params = new URLSearchParams();
      if (options.source) params.set('source', options.source);
      if (options.query) params.set('query', options.query);
      if (options.cursor) params.set('cursor', options.cursor);
      if (options.limit) params.set('limit', String(options.limit));
      if (options.parameterRange) params.set('parameter_range', options.parameterRange);
      if (options.downloadSizeRange) params.set('download_size_range', options.downloadSizeRange);
      if (options.quantization) params.set('quantization', options.quantization);
      if (options.minContext) params.set('min_context', String(options.minContext));
      if (options.includeUnknown != null) params.set('include_unknown', String(options.includeUnknown));
      const suffix = params.size ? `?${params.toString()}` : '';
      return request<LocalModelCatalogResponse>(`/api/v1/local-model-catalog${suffix}`);
    },

    resolve(reference: string): Promise<LocalModelCatalogItem> {
      return request<LocalModelCatalogItem>(
        `/api/v1/local-model-catalog/resolve?ref=${encodeURIComponent(reference)}`
      );
    },

    detail(repository: string, revisionSha?: string | null): Promise<LocalModelCatalogItem> {
      const params = new URLSearchParams({ repo: repository });
      if (revisionSha) params.set('revision_sha', revisionSha);
      return request<LocalModelCatalogItem>(
        `/api/v1/local-model-catalog/detail?${params.toString()}`
      );
    },

    plan(payload: LocalModelFitPlanRequest): Promise<LocalModelFitPlan> {
      return request<LocalModelFitPlan>('/api/v1/local-model-fit-plans', {
        method: 'POST',
        body: JSON.stringify(payload)
      });
    },

    deployments(): Promise<LocalModelDeployment[]> {
      return request<LocalModelDeployment[]>('/api/v1/local-model-deployments');
    },

    createDeployment(payload: LocalModelDeploymentCreate): Promise<LocalModelDeployment> {
      return request<LocalModelDeployment>('/api/v1/local-model-deployments', {
        method: 'POST',
        body: JSON.stringify(payload)
      });
    },

    createManagedDeployment(
      payload: LocalModelManagedDeploymentCreate
    ): Promise<LocalModelManagedDeploymentCreateResponse> {
      return request<LocalModelManagedDeploymentCreateResponse>(
        '/api/v1/local-model-deployments:managed',
        { method: 'POST', body: JSON.stringify(payload) }
      );
    },

    recommendProvider(payload: {
      requested_ref: string;
      selector?: LocalModelSelector;
      shared?: boolean;
    }): Promise<LocalModelProviderRecommendation> {
      return request<LocalModelProviderRecommendation>(
        '/api/v1/local-model-providers/recommendations',
        { method: 'POST', body: JSON.stringify(payload) }
      );
    },

    findOrCreateProvider(payload: {
      requested_ref: string;
      selector: LocalModelSelector;
      shared?: boolean;
      force_create?: boolean;
    }): Promise<LocalModelProviderFindOrCreateResponse> {
      return request<LocalModelProviderFindOrCreateResponse>(
        '/api/v1/local-model-providers:find-or-create',
        { method: 'POST', body: JSON.stringify(payload) }
      );
    },

    updateDeployment(
      deploymentId: string,
      payload: LocalModelDeploymentUpdate
    ): Promise<LocalModelDeployment> {
      return request<LocalModelDeployment>(
        `/api/v1/local-model-deployments/${encodeURIComponent(deploymentId)}`,
        { method: 'PATCH', body: JSON.stringify(payload) }
      );
    },

    attachManagedProvider(
      deploymentId: string,
      payload: { force_create_provider?: boolean }
    ): Promise<LocalModelManagedDeploymentCreateResponse> {
      return request<LocalModelManagedDeploymentCreateResponse>(
        `/api/v1/local-model-deployments/${encodeURIComponent(deploymentId)}:attach-managed-provider`,
        { method: 'POST', body: JSON.stringify(payload) }
      );
    },

    targets(deploymentId: string): Promise<LocalModelTargetStatus[]> {
      return request<LocalModelTargetStatus[]>(
        `/api/v1/local-model-deployments/${encodeURIComponent(deploymentId)}/targets`
      );
    },

    operations(deploymentId: string): Promise<LocalModelOperation[]> {
      return request<LocalModelOperation[]>(
        `/api/v1/local-model-deployments/${encodeURIComponent(deploymentId)}/operations`
      );
    },

    reconcile(deploymentId: string): Promise<LocalModelDeployment> {
      return request<LocalModelDeployment>(
        `/api/v1/local-model-deployments/${encodeURIComponent(deploymentId)}/reconciliation-requests`,
        { method: 'POST' }
      );
    }
  },

  skills: {
    list(): Promise<Skill[]> {
      return request<Skill[]>('/api/v1/skills', { timeoutMs: UI_LOAD_REQUEST_TIMEOUT_MS });
    },

    get(skillId: string): Promise<Skill> {
      return request<Skill>(`/api/v1/skills/${skillId}`);
    },

    create(data: SkillCreate): Promise<Skill> {
      return request<Skill>('/api/v1/skills', { method: 'POST', body: JSON.stringify(data) });
    },

    update(skillId: string, data: SkillUpdate): Promise<Skill> {
      return request<Skill>(`/api/v1/skills/${skillId}`, { method: 'PUT', body: JSON.stringify(data) });
    },

    delete(skillId: string): Promise<void> {
      return request<void>(`/api/v1/skills/${skillId}`, { method: 'DELETE' });
    },

    reset(skillId: string): Promise<Skill> {
      return request<Skill>(`/api/v1/skills/${skillId}/reset`, { method: 'POST' });
    },

    versions(skillId: string): Promise<SkillVersion[]> {
      return request<SkillVersion[]>(`/api/v1/skills/${skillId}/versions`);
    },

    restoreVersion(skillId: string, versionId: string): Promise<Skill> {
      return request<Skill>(`/api/v1/skills/${skillId}/versions/${versionId}/restore`, {
        method: 'POST'
      });
    },

    decomposePreview(skillId: string): Promise<SkillDecompositionPreview> {
      return request<SkillDecompositionPreview>(`/api/v1/skills/${skillId}/decompose-preview`, {
        method: 'POST'
      });
    },

    import(data: SkillImportRequest): Promise<Skill> {
      return request<Skill>('/api/v1/skills/import', { method: 'POST', body: JSON.stringify(data) });
    },

    export(skillId: string, format: string = 'skill_md'): Promise<SkillExportResponse> {
      return request<SkillExportResponse>(`/api/v1/skills/${skillId}/export?format=${format}`, { method: 'POST' });
    }
  },

  tasks: {
    list(params: Record<string, string | number | null | undefined> = {}): Promise<CursorPage<Task>> {
      return request<CursorPage<Task>>(`/api/v1/tasks${encodeQuery({ limit: 100, ...params })}`, {
        timeoutMs: UI_LOAD_REQUEST_TIMEOUT_MS
      });
    },

    async listAll(): Promise<Task[]> {
      return collectCursorPages((cursor) => this.list({ cursor }));
    },

    board(
      params: Record<string, string | number | null | undefined> = {},
      options: { signal?: AbortSignal } = {}
    ): Promise<TaskBoard> {
      return request<TaskBoard>(`/api/v1/tasks/board${encodeQuery({ limit: 20, ...params })}`, {
        timeoutMs: UI_LOAD_REQUEST_TIMEOUT_MS,
        signal: options.signal
      });
    },

    boardColumn(
      columnId: string,
      params: Record<string, string | number | null | undefined> = {},
      options: { signal?: AbortSignal } = {}
    ): Promise<TaskBoardColumn> {
      return request<TaskBoardColumn>(`/api/v1/tasks/board/${columnId}${encodeQuery({ limit: 20, ...params })}`, {
        timeoutMs: UI_LOAD_REQUEST_TIMEOUT_MS,
        signal: options.signal
      });
    },

    doneGroupTasks(groupKey: string, params: Record<string, string | number | null | undefined> = {}): Promise<CursorPage<TaskBoardItem>> {
      return request<CursorPage<TaskBoardItem>>(
        `/api/v1/tasks/board/done/groups/${encodeURIComponent(groupKey)}/tasks${encodeQuery({ limit: 20, ...params })}`,
        { timeoutMs: UI_LOAD_REQUEST_TIMEOUT_MS }
      );
    },

    detail(taskId: string): Promise<TaskDetail> {
      return request<TaskDetail>(`/api/v1/tasks/${taskId}`, { timeoutMs: UI_LOAD_REQUEST_TIMEOUT_MS });
    },

    summary(taskId: string): Promise<TaskDetail> {
      return request<TaskDetail>(`/api/v1/tasks/${taskId}/summary`, { timeoutMs: UI_LOAD_REQUEST_TIMEOUT_MS });
    },

    create(payload: Record<string, unknown>): Promise<Task> {
      return request<Task>('/api/v1/tasks', {
        method: 'POST',
        body: JSON.stringify(payload)
      });
    },

    update(taskId: string, payload: Record<string, unknown>): Promise<Task> {
      return request<Task>(`/api/v1/tasks/${taskId}`, {
        method: 'PATCH',
        body: JSON.stringify(payload)
      });
    },

    remove(taskId: string): Promise<{ ok: boolean; task_id: string; status: string }> {
      return request<{ ok: boolean; task_id: string; status: string }>(`/api/v1/tasks/${taskId}`, { method: 'DELETE' });
    },

    submit(taskId: string): Promise<{ ok: boolean; task_id: string; status: string }> {
      return request<{ ok: boolean; task_id: string; status: string }>(`/api/v1/tasks/${taskId}/submit`, { method: 'POST' });
    },

    pause(taskId: string): Promise<{ ok: boolean; task_id: string; status: string }> {
      return request<{ ok: boolean; task_id: string; status: string }>(`/api/v1/tasks/${taskId}/pause`, { method: 'POST' });
    },

    resume(taskId: string): Promise<{ ok: boolean; task_id: string; status: string }> {
      return request<{ ok: boolean; task_id: string; status: string }>(`/api/v1/tasks/${taskId}/resume`, { method: 'POST' });
    },

    rerun(taskId: string): Promise<TaskRerunResponse> {
      return request<TaskRerunResponse>(`/api/v1/tasks/${taskId}/rerun`, {
        method: 'POST'
      });
    },

    retry(
      taskId: string,
      resume?: { instruction: string; from_step?: string }
    ): Promise<{ ok: boolean; task_id: string; status: string }> {
      return request<{ ok: boolean; task_id: string; status: string }>(
        `/api/v1/tasks/${encodeURIComponent(taskId)}/retry`,
        resume ? { method: 'POST', body: JSON.stringify(resume) } : { method: 'POST' }
      );
    },

    chat(taskId: string): Promise<TaskChatResponse> {
      return request<TaskChatResponse>(`/api/v1/tasks/${taskId}/chat`, {
        method: 'POST'
      });
    },

    /** Get or create the task's control chat. */
    controlChat(taskId: string): Promise<TaskControlChatResponse> {
      return request<TaskControlChatResponse>(`/api/v1/tasks/${taskId}/control-chat`, {
        method: 'POST'
      });
    },

    /** The existing control chat, or null when none was opened yet. Never creates one. */
    async existingControlChat(taskId: string): Promise<TaskControlChatResponse | null> {
      try {
        return await request<TaskControlChatResponse>(`/api/v1/tasks/${taskId}/control-chat`);
      } catch (error) {
        if (error instanceof ApiError && error.code === 'control_chat_not_created') return null;
        throw error;
      }
    },

    stepChat(taskId: string, stepRunId: string): Promise<TaskChatResponse> {
      return request<TaskChatResponse>(`/api/v1/tasks/${taskId}/steps/${encodeURIComponent(stepRunId)}/chat`, {
        method: 'POST'
      });
    },

    cancel(taskId: string): Promise<{ ok: boolean; task_id: string; status: string }> {
      return request<{ ok: boolean; task_id: string; status: string }>(`/api/v1/tasks/${taskId}/cancel`, { method: 'POST' });
    },

    batchSubmit(taskIds: string[]): Promise<{ results: Array<Record<string, unknown>>; succeeded: number; failed: number }> {
      return request<{ results: Array<Record<string, unknown>>; succeeded: number; failed: number }>('/api/v1/tasks/batch-submit', {
        method: 'POST',
        body: JSON.stringify({ task_ids: taskIds })
      });
    },

    gateResponse(taskId: string, payload: Record<string, unknown>): Promise<{ ok: boolean; task_id: string; status: string }> {
      return request<{ ok: boolean; task_id: string; status: string }>(`/api/v1/tasks/${taskId}/gate-response`, {
        method: 'POST',
        body: JSON.stringify(payload)
      });
    },

    stepResponse(taskId: string, payload: QuestionSetReply): Promise<{ ok: boolean; task_id: string; status: string }> {
      return request<{ ok: boolean; task_id: string; status: string }>(`/api/v1/tasks/${taskId}/step-response`, {
        method: 'POST',
        body: JSON.stringify(payload)
      });
    },

    steps(taskId: string): Promise<StepRun[]> {
      return request<StepRun[]>(`/api/v1/tasks/${taskId}/steps`);
    },

    stepSummaries(
      taskId: string,
      params: Record<string, string | number | boolean | null | undefined> = {}
    ): Promise<CursorPage<StepRun>> {
      return request<CursorPage<StepRun>>(
        `/api/v1/tasks/${taskId}/steps/summary${encodeQuery({ limit: 100, latest_only: true, ...params })}`
      );
    },

    stepHistory(taskId: string, stepName: string): Promise<StepRun[]> {
      return request<StepRun[]>(`/api/v1/tasks/${taskId}/steps/${encodeURIComponent(stepName)}/history`);
    },

    stepHistorySummary(
      taskId: string,
      stepName: string,
      params: Record<string, string | number | boolean | null | undefined> = {}
    ): Promise<CursorPage<StepRun>> {
      return request<CursorPage<StepRun>>(
        `/api/v1/tasks/${taskId}/steps/${encodeURIComponent(stepName)}/summary${encodeQuery({ limit: 50, ...params })}`
      );
    },

    stepRunDetail(stepRunId: string): Promise<StepRun> {
      return request<StepRun>(`/api/v1/step-runs/${encodeURIComponent(stepRunId)}`);
    },

    stepRunDeliverable(stepRunId: string, deliverableId: string): Promise<Deliverable> {
      return request<Deliverable>(
        `/api/v1/step-runs/${encodeURIComponent(stepRunId)}/deliverables/${encodeURIComponent(deliverableId)}`
      );
    },

    comments(taskId: string): Promise<TaskComment[]> {
      return request<TaskComment[]>(`/api/v1/tasks/${taskId}/comments`);
    },

    addComment(taskId: string, payload: Record<string, unknown>): Promise<TaskComment> {
      return request<TaskComment>(`/api/v1/tasks/${taskId}/comments`, {
        method: 'POST',
        body: JSON.stringify(payload)
      });
    },

    workflowRun(taskId: string): Promise<WorkflowRun> {
      return request<WorkflowRun>(`/api/v1/tasks/${taskId}/workflow-run`);
    },

    addDependency(taskId: string, dependsOn: string, required = true): Promise<{ task_id: string; depends_on: string; required: boolean }> {
      return request<{ task_id: string; depends_on: string; required: boolean }>(`/api/v1/tasks/${taskId}/dependencies`, {
        method: 'POST',
        body: JSON.stringify({ depends_on: dependsOn, required })
      });
    },

    removeDependency(taskId: string, dependsOn: string): Promise<{ ok: boolean }> {
      return request<{ ok: boolean }>(`/api/v1/tasks/${taskId}/dependencies/${dependsOn}`, { method: 'DELETE' });
    }
  },

  projects: {
    list(params: { status?: string; q?: string; order_by_activity?: boolean } = {}): Promise<Project[]> {
      return request<Project[]>(`/api/v1/projects${encodeQuery(params)}`, {
        timeoutMs: UI_LOAD_REQUEST_TIMEOUT_MS, coalesceMetadata: true
      });
    },

    detail(projectId: string): Promise<Project> {
      return request<Project>(`/api/v1/projects/${encodeURIComponent(projectId)}`);
    },

    create(payload: Record<string, unknown>): Promise<Project> {
      return request<Project>('/api/v1/projects', { method: 'POST', body: JSON.stringify(payload) });
    },

    update(projectId: string, payload: Record<string, unknown>): Promise<Project> {
      return request<Project>(`/api/v1/projects/${encodeURIComponent(projectId)}`, {
        method: 'PATCH',
        body: JSON.stringify(payload)
      });
    },

    remove(projectId: string): Promise<Project> {
      return request<Project>(`/api/v1/projects/${encodeURIComponent(projectId)}`, { method: 'DELETE' });
    },

    addSource(projectId: string, payload: Record<string, unknown>): Promise<ProjectSource> {
      return request<ProjectSource>(`/api/v1/projects/${encodeURIComponent(projectId)}/sources`, {
        method: 'POST',
        body: JSON.stringify(payload)
      });
    },

    updateSource(projectId: string, sourceId: string, payload: Record<string, unknown>): Promise<ProjectSource> {
      return request<ProjectSource>(`/api/v1/projects/${encodeURIComponent(projectId)}/sources/${encodeURIComponent(sourceId)}`, {
        method: 'PATCH',
        body: JSON.stringify(payload)
      });
    },

    deleteSource(projectId: string, sourceId: string): Promise<{ ok: boolean }> {
      return request<{ ok: boolean }>(`/api/v1/projects/${encodeURIComponent(projectId)}/sources/${encodeURIComponent(sourceId)}`, { method: 'DELETE' });
    },

    attachWorkflow(projectId: string, workflowId: string): Promise<Project> {
      return request<Project>(`/api/v1/projects/${encodeURIComponent(projectId)}/workflows/${encodeURIComponent(workflowId)}`, { method: 'POST' });
    },

    detachWorkflow(projectId: string, workflowId: string): Promise<Project> {
      return request<Project>(`/api/v1/projects/${encodeURIComponent(projectId)}/workflows/${encodeURIComponent(workflowId)}`, { method: 'DELETE' });
    },

    grants(projectId: string): Promise<ProjectGrant[]> {
      return request<ProjectGrant[]>(`/api/v1/projects/${encodeURIComponent(projectId)}/grants`);
    },

    knowledgebases(projectId: string): Promise<KnowledgebaseModel[]> {
      return request(`/api/v1/projects/${encodeURIComponent(projectId)}/knowledgebases`);
    },

    assignKnowledgebase(projectId: string, id: string, assigned: boolean): Promise<{ assigned: boolean }> {
      return request(`/api/v1/projects/${encodeURIComponent(projectId)}/knowledgebases/${encodeURIComponent(id)}`, {
        method: assigned ? 'PUT' : 'DELETE',
      });
    },

    createGrant(projectId: string, payload: Record<string, unknown>): Promise<ProjectGrant> {
      return request<ProjectGrant>(`/api/v1/projects/${encodeURIComponent(projectId)}/grants`, {
        method: 'POST',
        body: JSON.stringify(payload)
      });
    },

    revokeGrant(projectId: string, grantId: string): Promise<{ ok: boolean }> {
      return request<{ ok: boolean }>(`/api/v1/projects/${encodeURIComponent(projectId)}/grants/${encodeURIComponent(grantId)}`, { method: 'DELETE' });
    },

    updateGrant(projectId: string, grantId: string, permission: ProjectGrantRole): Promise<ProjectGrant> {
      return request<ProjectGrant>(`/api/v1/projects/${encodeURIComponent(projectId)}/grants/${encodeURIComponent(grantId)}`, {
        method: 'PATCH',
        body: JSON.stringify({ permission })
      });
    },

    leave(projectId: string, makePrivate = false): Promise<{ ok: boolean; made_private: number }> {
      return request<{ ok: boolean; made_private: number }>(`/api/v1/projects/${encodeURIComponent(projectId)}/leave`, {
        method: 'POST',
        body: JSON.stringify({ make_private: makePrivate })
      });
    },

    agents(projectId: string): Promise<ProjectAgent[]> {
      return request<ProjectAgent[]>(`/api/v1/projects/${encodeURIComponent(projectId)}/agents`);
    },

    upsertAgent(projectId: string, agentId: string, payload: { is_default?: boolean; executor_scope?: ExecutorScope; shared_with_members?: boolean }): Promise<ProjectAgent> {
      return request<ProjectAgent>(`/api/v1/projects/${encodeURIComponent(projectId)}/agents/${encodeURIComponent(agentId)}`, {
        method: 'PUT',
        body: JSON.stringify(payload)
      });
    },

    removeAgent(projectId: string, agentId: string): Promise<{ ok: boolean }> {
      return request<{ ok: boolean }>(`/api/v1/projects/${encodeURIComponent(projectId)}/agents/${encodeURIComponent(agentId)}`, { method: 'DELETE' });
    },

    conversations(projectId: string, params: { agent_id?: string; limit?: number } = {}): Promise<Conversation[]> {
      return request<Conversation[]>(`/api/v1/projects/${encodeURIComponent(projectId)}/conversations${encodeQuery(params)}`);
    },

    tasks(projectId: string, params: { limit?: number } = {}): Promise<ProjectTaskSummary[]> {
      return request<ProjectTaskSummary[]>(`/api/v1/projects/${encodeURIComponent(projectId)}/tasks${encodeQuery(params)}`);
    },

    activity(projectId: string, params: { limit?: number } = {}): Promise<ProjectActivity> {
      return request<ProjectActivity>(`/api/v1/projects/${encodeURIComponent(projectId)}/activity${encodeQuery(params)}`);
    },

    conversationsPage(projectId: string, cursor: string | null, agentId: string, signal: AbortSignal): Promise<CursorPage<Conversation>> {
      return request(`/api/v1/projects/${encodeURIComponent(projectId)}/conversations/page${encodeQuery({ cursor, agent_id: agentId || undefined, limit: 30 })}`, { signal });
    },

    tasksPage(projectId: string, cursor: string | null, signal: AbortSignal): Promise<CursorPage<ProjectTaskSummary>> {
      return request(`/api/v1/projects/${encodeURIComponent(projectId)}/tasks/page${encodeQuery({ cursor, limit: 30 })}`, { signal });
    },

    agentProjects(agentId: string): Promise<AgentProjectAssignment[]> {
      return request<AgentProjectAssignment[]>(`/api/v1/agents/${encodeURIComponent(agentId)}/projects`);
    },

    generateAvatar(projectId: string): Promise<{ avatar_image_id: string; avatar_url: string }> {
      return request<{ avatar_image_id: string; avatar_url: string }>(`/api/v1/projects/${encodeURIComponent(projectId)}/avatar/generate`, { method: 'POST' });
    }
  },

  hooks: {
    list(): Promise<{ items: AgentHook[] }> {
      return request('/api/v1/hooks');
    },
    create(definition: HookDefinition): Promise<AgentHook> {
      return request('/api/v1/hooks', { method: 'POST', body: JSON.stringify(definition) });
    },
    update(hook: AgentHook, definition: HookDefinition): Promise<AgentHook> {
      return request(`/api/v1/hooks/${encodeURIComponent(hook.hook_id)}?expected_revision=${hook.revision}`,
        { method: 'PUT', body: JSON.stringify(definition) });
    },
    remove(hook: AgentHook): Promise<{ ok: boolean }> {
      return request(`/api/v1/hooks/${encodeURIComponent(hook.hook_id)}?expected_revision=${hook.revision}`,
        { method: 'DELETE' });
    },
    assignments(agentId: string): Promise<{ items: HookAssignment[] }> {
      return request(`/api/v1/agents/${encodeURIComponent(agentId)}/hooks`);
    },
    assign(agentId: string, assignment: HookAssignment): Promise<HookAssignment> {
      return request(`/api/v1/agents/${encodeURIComponent(agentId)}/hooks`,
        { method: 'PUT', body: JSON.stringify(assignment) });
    },
    unassign(agentId: string, hookId: string): Promise<{ ok: boolean }> {
      return request(`/api/v1/agents/${encodeURIComponent(agentId)}/hooks/${encodeURIComponent(hookId)}`,
        { method: 'DELETE' });
    },
    runs(agentId?: string): Promise<{ items: HookRun[] }> {
      return request(`/api/v1/hooks/runs${encodeQuery({ agent_id: agentId })}`);
    }
  },
  workflows: {
    list(cursor: string | null = null, params?: { include_disabled?: boolean; include_ephemeral?: boolean; project_id?: string | null }): Promise<CursorPage<Workflow>> {
      return request<CursorPage<Workflow>>(
        `/api/v1/workflows${encodeQuery({ cursor, limit: 100, ...params })}`,
        { timeoutMs: UI_LOAD_REQUEST_TIMEOUT_MS }
      );
    },

    async listAll(params?: { include_disabled?: boolean; include_ephemeral?: boolean; project_id?: string | null }): Promise<Workflow[]> {
      return collectCursorPages((cursor) => this.list(cursor, params));
    },

    detail(workflowId: string): Promise<Workflow> {
      return request<Workflow>(`/api/v1/workflows/${workflowId}`);
    },

    stepProfiles(): Promise<StepProfileDefinition[]> {
      return request<StepProfileDefinition[]>('/api/v1/workflows/step-profiles');
    },

    create(payload: Record<string, unknown>): Promise<Workflow> {
      return request<Workflow>('/api/v1/workflows', {
        method: 'POST',
        body: JSON.stringify(payload)
      });
    },

    update(workflowId: string, payload: Record<string, unknown>): Promise<Workflow> {
      return request<Workflow>(`/api/v1/workflows/${workflowId}`, {
        method: 'PUT',
        body: JSON.stringify(payload)
      });
    },

    remove(workflowId: string): Promise<{ ok: boolean }> {
      return request<{ ok: boolean }>(`/api/v1/workflows/${workflowId}`, { method: 'DELETE' });
    },

    duplicate(workflowId: string): Promise<Workflow> {
      return request<Workflow>(`/api/v1/workflows/${workflowId}/duplicate`, { method: 'POST' });
    },

    resetOverrides(workflowId: string): Promise<{ ok: boolean }> {
      return request<{ ok: boolean }>(`/api/v1/workflows/${workflowId}/reset-overrides`, { method: 'POST' });
    },

    disable(workflowId: string): Promise<Workflow> {
      return request<Workflow>(`/api/v1/workflows/${workflowId}/disable`, { method: 'POST' });
    },

    enable(workflowId: string): Promise<Workflow> {
      return request<Workflow>(`/api/v1/workflows/${workflowId}/enable`, { method: 'POST' });
    }
  },

  schedules: {
    list(params: Record<string, string | boolean | null | undefined> = {}): Promise<Schedule[]> {
      return request<Schedule[]>(`/api/v1/schedules${encodeQuery(params)}`, { coalesceMetadata: true });
    },

    detail(scheduleId: string): Promise<Schedule> {
      return request<Schedule>(`/api/v1/schedules/${scheduleId}`);
    },

    create(payload: Record<string, unknown>): Promise<Schedule> {
      return request<Schedule>('/api/v1/schedules', {
        method: 'POST',
        body: JSON.stringify(payload)
      });
    },

    update(scheduleId: string, payload: Record<string, unknown>): Promise<Schedule> {
      return request<Schedule>(`/api/v1/schedules/${scheduleId}`, {
        method: 'PUT',
        body: JSON.stringify(payload)
      });
    },

    remove(scheduleId: string): Promise<void> {
      return request<void>(`/api/v1/schedules/${scheduleId}`, { method: 'DELETE' });
    },

    trigger(scheduleId: string): Promise<ScheduleTriggerResponse> {
      return request<ScheduleTriggerResponse>(`/api/v1/schedules/${scheduleId}/trigger`, { method: 'POST' });
    },

    enable(scheduleId: string): Promise<Schedule> {
      return request<Schedule>(`/api/v1/schedules/${scheduleId}/enable`, { method: 'POST' });
    },

    disable(scheduleId: string): Promise<Schedule> {
      return request<Schedule>(`/api/v1/schedules/${scheduleId}/disable`, { method: 'POST' });
    },

    runs(scheduleId: string, limit = 20): Promise<ScheduleRun[]> {
      return request<ScheduleRun[]>(`/api/v1/schedules/${scheduleId}/runs${encodeQuery({ limit })}`);
    }
  },

  settings: {
    list(): Promise<SettingsCategory[]> {
      return request<SettingsCategory[]>('/api/v1/settings');
    },

    detail(key: string): Promise<Setting> {
      return request<Setting>(`/api/v1/settings/${key}`);
    },

    update(key: string, value: unknown): Promise<Setting> {
      return request<Setting>(`/api/v1/settings/${key}`, {
        method: 'PUT',
        body: JSON.stringify({ value })
      });
    },

    reset(key: string): Promise<Setting> {
      return request<Setting>(`/api/v1/settings/${key}`, {
        method: 'DELETE'
      });
    },

    stepProfiles(): Promise<StepProfileDefinition[]> {
      return request<StepProfileDefinition[]>('/api/v1/settings/step-profiles');
    },

    createStepProfile(payload: Record<string, unknown>): Promise<StepProfileDefinition> {
      return request<StepProfileDefinition>('/api/v1/settings/step-profiles', {
        method: 'POST',
        body: JSON.stringify(payload)
      });
    },

    updateStepProfile(profileId: string, payload: Record<string, unknown>): Promise<StepProfileDefinition> {
      return request<StepProfileDefinition>(`/api/v1/settings/step-profiles/${profileId}`, {
        method: 'PUT',
        body: JSON.stringify(payload)
      });
    },

    /** Reset a system profile, or delete a custom one (moving its uses to the replacement). */
    resetStepProfile(profileId: string, replacementProfileId?: string): Promise<StepProfileDefinition> {
      const query = replacementProfileId
        ? `?replacement_profile_id=${encodeURIComponent(replacementProfileId)}`
        : '';
      return request<StepProfileDefinition>(`/api/v1/settings/step-profiles/${encodeURIComponent(profileId)}${query}`, {
        method: 'DELETE'
      });
    },

    duplicateStepProfile(profileId: string, payload: { profile_id: string; name?: string }): Promise<StepProfileDefinition> {
      return request<StepProfileDefinition>(`/api/v1/settings/step-profiles/${encodeURIComponent(profileId)}/duplicate`, {
        method: 'POST',
        body: JSON.stringify(payload)
      });
    },

    stepProfileReferences(profileId: string): Promise<StepProfileReferences> {
      return request<StepProfileReferences>(`/api/v1/settings/step-profiles/${encodeURIComponent(profileId)}/references`);
    }
  },

  userPreferences: {
    get(): Promise<UserPreferences> {
      return request<UserPreferences>('/api/v1/user-preferences');
    },

    update(payload: UserPreferences): Promise<UserPreferences> {
      return request<UserPreferences>('/api/v1/user-preferences', {
        method: 'PUT',
        body: JSON.stringify(payload)
      });
    }
  },

  llmProviders: {
    list(): Promise<CursorPage<LLMProvider>> {
      return request<CursorPage<LLMProvider>>('/api/v1/llm-providers');
    },

    detail(providerId: string): Promise<LLMProvider> {
      return request<LLMProvider>(`/api/v1/llm-providers/${providerId}`);
    },

    create(payload: Record<string, unknown>): Promise<LLMProvider> {
      return request<LLMProvider>('/api/v1/llm-providers', {
        method: 'POST',
        body: JSON.stringify(payload)
      });
    },

    update(providerId: string, payload: Record<string, unknown>): Promise<LLMProvider> {
      return request<LLMProvider>(`/api/v1/llm-providers/${providerId}`, {
        method: 'PUT',
        body: JSON.stringify(payload)
      });
    },

    remove(providerId: string): Promise<{ ok: boolean }> {
      return request<{ ok: boolean }>(`/api/v1/llm-providers/${providerId}`, { method: 'DELETE' });
    },

    test(providerId: string): Promise<ProviderTestResult & { provider_id: string }> {
      return request<ProviderTestResult & { provider_id: string }>(`/api/v1/llm-providers/${providerId}/test`, {
        method: 'POST'
      });
    },

    discoverModels(providerId: string): Promise<{ provider_id: string; models: ModelEntry[] }> {
      return request<{ provider_id: string; models: ModelEntry[] }>(`/api/v1/llm-providers/${providerId}/discover-models`, {
        method: 'POST'
      });
    },

    setDefault(providerId: string): Promise<{ ok: boolean }> {
      return request<{ ok: boolean }>(`/api/v1/llm-providers/${providerId}/set-default`, { method: 'POST' });
    },

    discoverModelsPreview(payload: {
      provider_id?: string;
      preset: string;
      base_url: string;
      catalog_provider?: string;
      api_key?: string;
      secret_name?: string;
      env_var?: string;
      location?: string;
      executor_id?: string;
      executor_labels?: Record<string, string>;
      aws_region_name?: string;
      aws_profile_name?: string;
    }): Promise<{ models: ModelEntry[] }> {
      return request<{ models: ModelEntry[] }>('/api/v1/llm-providers/discover-models-preview', {
        method: 'POST',
        body: JSON.stringify(payload)
      });
    },

    enrichModels(providerId: string, modelIds: string[]): Promise<{ models: ModelEntry[] }> {
      return request<{ models: ModelEntry[] }>(`/api/v1/llm-providers/${providerId}/enrich-models`, {
        method: 'POST',
        body: JSON.stringify({ model_ids: modelIds })
      });
    },

    enrichModelsPreview(payload: {
      preset: string;
      base_url: string;
      catalog_provider?: string;
      model_ids: string[];
      api_key?: string;
      secret_name?: string;
      env_var?: string;
    }): Promise<{ models: ModelEntry[] }> {
      return request<{ models: ModelEntry[] }>('/api/v1/llm-providers/enrich-models-preview', {
        method: 'POST',
        body: JSON.stringify(payload)
      });
    },

    startChatgptOAuth(providerId: string): Promise<LLMProviderOAuthStatus> {
      return request<LLMProviderOAuthStatus>(`/api/v1/llm-providers/${providerId}/oauth/chatgpt/start`, {
        method: 'POST'
      });
    },

    chatgptOAuthStatus(providerId: string): Promise<LLMProviderOAuthStatus> {
      return request<LLMProviderOAuthStatus>(`/api/v1/llm-providers/${providerId}/oauth/chatgpt/status`);
    },

    startAnthropicOAuth(providerId: string): Promise<LLMProviderOAuthStatus> {
      return request<LLMProviderOAuthStatus>(`/api/v1/llm-providers/${providerId}/oauth/anthropic/start`, {
        method: 'POST'
      });
    },

    completeAnthropicOAuth(providerId: string, callbackInput: string): Promise<LLMProviderOAuthStatus> {
      return request<LLMProviderOAuthStatus>(`/api/v1/llm-providers/${providerId}/oauth/anthropic/complete`, {
        method: 'POST',
        body: JSON.stringify({ callback_input: callbackInput })
      });
    },

    anthropicOAuthStatus(providerId: string): Promise<LLMProviderOAuthStatus> {
      return request<LLMProviderOAuthStatus>(`/api/v1/llm-providers/${providerId}/oauth/anthropic/status`);
    },

    codexUsage(providerId: string): Promise<CodexUsage> {
      return request<CodexUsage>(`/api/v1/llm-providers/${providerId}/codex/usage`);
    },

    providerUsage(providerId: string): Promise<ProviderUsage> {
      return request<ProviderUsage>(`/api/v1/llm-providers/${providerId}/usage`);
    },

    monitorList(): Promise<ProviderMonitor[]> {
      return request<ProviderMonitor[]>('/api/v1/provider-monitor');
    },

    monitor(providerId: string): Promise<ProviderMonitor> {
      return request<ProviderMonitor>(`/api/v1/provider-monitor/${encodeURIComponent(providerId)}`);
    },

    refreshMonitor(providerId: string): Promise<ProviderMonitor> {
      return request<ProviderMonitor>(`/api/v1/provider-monitor/${encodeURIComponent(providerId)}/refresh`, { method: 'POST' });
    },

    clearChatgptOAuth(providerId: string): Promise<{ ok: boolean }> {
      return request<{ ok: boolean }>(`/api/v1/llm-providers/${providerId}/oauth/chatgpt`, {
        method: 'DELETE'
      });
    },

    clearAnthropicOAuth(providerId: string): Promise<{ ok: boolean }> {
      return request<{ ok: boolean }>(`/api/v1/llm-providers/${providerId}/oauth/anthropic`, {
        method: 'DELETE'
      });
    },

  },

  inferenceRoutes: {
    list(): Promise<{ routes: InferenceRoute[] }> {
      return request('/api/v1/inference-routes');
    },
    create(config: InferenceRouteConfig, ownerScope: InferenceRouteScope): Promise<InferenceRoute> {
      return request('/api/v1/inference-routes', {
        method: 'POST', body: JSON.stringify({...config, owner_scope: ownerScope})
      });
    },
    update(route: InferenceRoute, config: InferenceRouteConfig, ownerScope: InferenceRouteScope): Promise<InferenceRoute> {
      return request(`/api/v1/inference-routes/${encodeURIComponent(route.route_id)}`, {
        method: 'PUT', body: JSON.stringify({config, expected_revision: route.revision, owner_scope: ownerScope})
      });
    },
    remove(route: InferenceRoute): Promise<{deleted: boolean}> {
      return request(`/api/v1/inference-routes/${encodeURIComponent(route.route_id)}?expected_revision=${route.revision}`, {
        method: 'DELETE'
      });
    }
  },
  modelRouting: {
    get(): Promise<ModelRouting> {
      return request<ModelRouting>('/api/v1/model-routing');
    },

    update(payload: Record<string, unknown>): Promise<ModelRouting> {
      return request<ModelRouting>('/api/v1/model-routing', {
        method: 'PUT',
        body: JSON.stringify(payload)
      });
    }
  },

  tts: {
    voices(target?: { provider_id?: string; model?: string }): Promise<{ provider_id: string; model: string; default_voice: string; voices: Array<{ voice_id: string; name: string }> }> {
      const query = new URLSearchParams();
      if (target?.provider_id) query.set('provider_id', target.provider_id);
      if (target?.model) query.set('model', target.model);
      return request(`/api/v1/tts/voices${query.size ? `?${query}` : ''}`);
    },
    capabilities(agentId?: string): Promise<SpeechCapabilities> {
      const query = agentId ? `?${new URLSearchParams({ agent_id: agentId })}` : '';
      return request(`/api/v1/tts/capabilities${query}`);
    },
    async *stream(payload: TtsSynthesizeRequest, opts: { signal?: AbortSignal; timeoutMs?: number } = {}): AsyncGenerator<SpeechStreamEvent> {
      const lease = documentCoordination().capture();
      const controller = new AbortController();
      const signal = AbortSignal.any([controller.signal, lease.signal]);
      const abort = () => controller.abort();
      opts.signal?.addEventListener('abort', abort, { once: true });
      if (opts.signal?.aborted) controller.abort();
      const timer = setTimeout(abort, opts.timeoutMs ?? 600_000);
      let reader: ReadableStreamDefaultReader<Uint8Array> | undefined;
      let releaseResponse: (() => void) | undefined;
      const cancelRead = () => { void reader?.cancel(signal.reason).catch(() => {}); };
      try {
        await lease.validate();
        signal.throwIfAborted();
        const response = await fetchWithTimeout(apiUrl('/api/v1/tts/stream'), {
          method: 'POST', credentials: 'include',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify(payload), signal,
        }, { timeoutMs: 0 });
        releaseResponse = cancelResponseOnAbort(response, signal);
        await lease.validate();
        signal.throwIfAborted();
        if (!response.ok || !response.body) throw new Error('Speech streaming failed');
        reader = response.body.getReader();
        releaseResponse();
        releaseResponse = undefined;
        signal.addEventListener('abort', cancelRead, { once: true });
        signal.throwIfAborted();
        const decoder = new TextDecoder();
        let pending = '';
        let complete = false;
        while (true) {
          const { value, done } = await reader.read();
          await lease.validate();
          signal.throwIfAborted();
          pending += done ? decoder.decode() : decoder.decode(value, { stream: true });
          let boundary: number;
          while ((boundary = pending.indexOf('\n')) >= 0) {
            const line = pending.slice(0, boundary);
            pending = pending.slice(boundary + 1);
            if (line.length > 131_072 || complete) throw new Error('Invalid speech stream');
            if (!line) continue;
            const event = JSON.parse(line) as SpeechStreamEvent;
            await lease.validate();
            signal.throwIfAborted();
            if (event.type === 'error') throw new Error('Speech streaming failed');
            complete = event.type === 'complete';
            yield event;
          }
          if (pending.length > 131_072) throw new Error('Speech frame is too large');
          if (done) {
            if (pending.trim() || !complete) throw new Error('Speech ended before completion');
            return;
          }
        }
      } finally {
        clearTimeout(timer);
        opts.signal?.removeEventListener('abort', abort);
        signal.removeEventListener('abort', cancelRead);
        await reader?.cancel().catch(() => {});
        reader?.releaseLock();
        releaseResponse?.();
        controller.abort();
      }
    },
    synthesize(payload: TtsSynthesizeRequest, opts: { signal?: AbortSignal; timeoutMs?: number } = {}): Promise<TtsSynthesizeResponse> {
      return request<TtsSynthesizeResponse>('/api/v1/tts/synthesize', {
        method: 'POST',
        body: JSON.stringify(payload),
        signal: opts.signal,
        timeoutMs: opts.timeoutMs ?? DISABLE_API_REQUEST_TIMEOUT_MS
      });
    }
  },

  stt: {
    async transcribe(file: Blob, opts: { filename?: string; language?: string; prompt?: string; signal?: AbortSignal } = {}): Promise<SttTranscribeResponse> {
      const form = new FormData();
      form.append('file', file, opts.filename ?? 'voice-input.webm');
      if (opts.language) form.append('language', opts.language);
      if (opts.prompt) form.append('prompt', opts.prompt);
      const response = await fetchWithTimeout('/api/v1/stt/transcribe', {
        method: 'POST',
        body: form,
        credentials: 'include',
        signal: opts.signal
      }, { timeoutMs: DISABLE_API_REQUEST_TIMEOUT_MS });
      if (!response.ok) {
        let detail = 'Transcription failed';
        try {
          const body = await response.json();
          detail = body?.error?.message ?? detail;
        } catch {
          // ignore
        }
        throw new Error(detail);
      }
      return response.json();
    },

    async transcribeArtifact(artifactId: string, opts: { language?: string; prompt?: string } = {}): Promise<SttTranscribeResponse> {
      const form = new FormData();
      form.append('artifact_id', artifactId);
      if (opts.language) form.append('language', opts.language);
      if (opts.prompt) form.append('prompt', opts.prompt);
      const response = await fetchWithTimeout('/api/v1/stt/transcribe', {
        method: 'POST',
        body: form,
        credentials: 'include'
      }, { timeoutMs: DISABLE_API_REQUEST_TIMEOUT_MS });
      if (!response.ok) {
        let detail = 'Transcription failed';
        try {
          const body = await response.json();
          detail = body?.error?.message ?? detail;
        } catch {
          // ignore
        }
        throw new Error(detail);
      }
      return response.json();
    }
  },

  webConfig: {
    status(): Promise<WebConfigStatus> {
      return request<WebConfigStatus>('/api/v1/web-config/status');
    },

    updateBackend(backend: string, payload: WebBackendUpdatePayload): Promise<WebConfigStatus> {
      return request<WebConfigStatus>(`/api/v1/web-config/backends/${encodeURIComponent(backend)}`, {
        method: 'PUT',
        body: JSON.stringify(payload)
      });
    },

    updateDefaults(payload: WebDefaultsUpdatePayload): Promise<WebConfigStatus> {
      return request<WebConfigStatus>('/api/v1/web-config/defaults', {
        method: 'PUT',
        body: JSON.stringify(payload)
      });
    }
  },

  secrets: {
    list(): Promise<SecretMetadata[]> {
      return request<SecretMetadata[]>('/api/v1/secrets');
    },

    upsert(payload: Record<string, unknown>): Promise<{ ok: boolean }> {
      return request<{ ok: boolean }>('/api/v1/secrets', {
        method: 'POST',
        body: JSON.stringify(payload)
      });
    },

    remove(name: string, scope = 'user', agentId: string | null = null): Promise<{ ok: boolean }> {
      return request<{ ok: boolean }>(`/api/v1/secrets/${name}${encodeQuery({ scope, agent_id: agentId })}`, {
        method: 'DELETE'
      });
    }
  },

  credentials: {
    list(): Promise<CredentialMetadata[]> {
      return request<CredentialMetadata[]>('/api/v1/credentials');
    },

    upsert(payload: Record<string, unknown>): Promise<CredentialMetadata> {
      return request<CredentialMetadata>('/api/v1/credentials', {
        method: 'POST',
        body: JSON.stringify(payload)
      });
    },

    revoke(credentialId: string): Promise<{ ok: boolean }> {
      return request<{ ok: boolean }>(`/api/v1/credentials/${encodeURIComponent(credentialId)}/revoke`, {
        method: 'POST'
      });
    },

    remove(credentialId: string): Promise<{ ok: boolean }> {
      return request<{ ok: boolean }>(`/api/v1/credentials/${encodeURIComponent(credentialId)}`, {
        method: 'DELETE'
      });
    }
  },

  sessions: {
    detail(sessionId: string, options: { signal?: AbortSignal } = {}): Promise<Session> {
      return request<Session>(`/api/v1/sessions/${sessionId}`, { signal: options.signal });
    },

    cancel(sessionId: string): Promise<{ ok: boolean; session_id: string }> {
      return request<{ ok: boolean; session_id: string }>(`/api/v1/sessions/${sessionId}/cancel`, { method: 'POST' });
    },

    intarisDetail(sessionId: string): Promise<IntarisSessionDetail> {
      return request<IntarisSessionDetail>(`/api/v1/sessions/${sessionId}/intaris`);
    }
  },

  escalations: {
    list(sessionId?: string | null): Promise<Escalation[]> {
      return request<Escalation[]>(`/api/v1/escalations${encodeQuery({ session_id: sessionId })}`);
    },

    resolve(callId: string, payload: { decision: string; note?: string }): Promise<{ ok: boolean; call_id: string; decision: string }> {
      return request<{ ok: boolean; call_id: string; decision: string }>(`/api/v1/escalations/${callId}/resolve`, {
        method: 'POST',
        body: JSON.stringify(payload)
      });
    }
  },

  notifications: {
    list(
      conversationId?: string | null,
      params: { taskId?: string | null; sessionId?: string | null; signal?: AbortSignal } = {}
    ): Promise<Notification[]> {
      return request<Notification[]>(
        `/api/v1/notifications${encodeQuery({
          conversation_id: conversationId,
          task_id: params.taskId ?? null,
          session_id: params.sessionId ?? null,
        })}`, { signal: params.signal }
      );
    },

    get(notificationId: string): Promise<Notification> {
      return request<Notification>(`/api/v1/notifications/${encodeURIComponent(notificationId)}`);
    },

    resolve(notificationId: string, payload: { decision: string; note?: string; response?: string; feedback?: string; response_payload?: Record<string, unknown>; credential?: CredentialUpsertPayload }): Promise<{ ok: boolean; notification_id: string; decision: string }> {
      return request<{ ok: boolean; notification_id: string; decision: string }>(`/api/v1/notifications/${notificationId}/resolve`, {
        method: 'POST',
        body: JSON.stringify(payload)
      });
    }
  },

  inbox: {
    list(params: { cursor?: string | null; unread?: boolean; limit?: number } = {}): Promise<InboxPage> {
      return request<InboxPage>(`/api/v1/inbox${encodeQuery(params)}`);
    },
    markRead(notificationIds: string[]): Promise<{ ok: boolean }> {
      return request<{ ok: boolean }>('/api/v1/inbox/read', {
        method: 'POST',
        body: JSON.stringify({ notification_ids: notificationIds }),
      });
    },
  },

  attentionActions: {
    get(actionId: string): Promise<AttentionActionDetail> {
      return request<AttentionActionDetail>(
        `/api/v1/attention-actions/${encodeURIComponent(actionId)}`
      );
    },

    resolve(
      actionId: string,
      payload: AttentionActionResolvePayload
    ): Promise<AttentionActionResolveResponse> {
      return request<AttentionActionResolveResponse>(
        `/api/v1/attention-actions/${encodeURIComponent(actionId)}/resolve`,
        { method: 'POST', body: JSON.stringify(payload) }
      );
    }
  },

  push: {
    vapidPublicKey(): Promise<VapidPublicKeyResponse> {
      return request<VapidPublicKeyResponse>('/api/v1/push/vapid-public-key');
    },

    subscribe(payload: PushSubscriptionPayload): Promise<PushSubscriptionResponse> {
      return request<PushSubscriptionResponse>('/api/v1/push/subscriptions', {
        method: 'POST',
        body: JSON.stringify(payload)
      });
    },

    status(): Promise<PushSubscriptionStatusResponse> {
      return request<PushSubscriptionStatusResponse>('/api/v1/push/subscriptions/status');
    },

    test(): Promise<PushSubscriptionTestResponse> {
      return request<PushSubscriptionTestResponse>('/api/v1/push/subscriptions/test', {
        method: 'POST'
      });
    },

    unsubscribe(endpoint: string): Promise<{ ok: boolean; removed: boolean }> {
      return request<{ ok: boolean; removed: boolean }>('/api/v1/push/subscriptions/unsubscribe', {
        method: 'POST',
        body: JSON.stringify({ endpoint })
      });
    }
  }
};

export async function safeRequest<T>(run: () => Promise<T>, fallback: T): Promise<T> {
  try {
    return await run();
  } catch (error) {
    reportError('API request failed', error, { fallback: true });
    return fallback;
  }
}

export function asApiError(error: unknown): ApiError {
  if (error instanceof ApiError) {
    return error;
  }
  if (isRecord(error) && typeof error.status === 'number') {
    return new ApiError(toErrorMessage(error), {
      code: typeof error.code === 'string' ? error.code : undefined,
      status: error.status,
      details: isRecord(error.details) ? error.details : null
    });
  }

  return new ApiError(toErrorMessage(error), { status: 500 });
}
