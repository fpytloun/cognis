<script lang="ts">
  import { goto } from '$app/navigation';
  import { onDestroy, onMount, tick, untrack } from 'svelte';
  import ParentChatLink from './ParentChatLink.svelte';
  import ManagedConversationControls from '$lib/components/ManagedConversationControls.svelte';
  import { performManagedAction, type ManagedAction } from '$lib/chat-v2/managed-actions';
  import CompactConversationChat from '$lib/components/chat-v2/CompactConversationChat.svelte';
  import SharedInspectorTabs from '$lib/components/inspector/SharedInspectorTabs.svelte';
  import SessionDetailsButton from '$lib/components/session/SessionDetailsButton.svelte';
  import { childViewForWorkstream, childViewScope } from '$lib/childView';
  import { provideChatNavigation } from '$lib/chat-v2/navigation';
  import {
    conversationTimelineScope,
    sessionTimelineScope,
    type CommandV2Response,
    type RuntimeOverlaySnapshot,
    type WorkstreamRef,
    type TimelineScope,
    type WorkCategory,
  } from '$lib/chat-v2/types';
  import {
    activeRootSessionLineageIds,
  } from '$lib/ongoing-work';
  import {
    diagnosticsFreshness,
    FocusedSessionDiagnosticsController,
    type FocusedSessionDiagnosticsState,
  } from '$lib/focusedSessionDiagnostics';
  import { chatV2Api } from '$lib/chat-v2/api';
  import { api } from '$lib/api/client';
  import { wsClient } from '$lib/ws/client';
  import {
    INSPECTOR_MAX_WIDTH,
    INSPECTOR_MIN_WIDTH,
  } from '$lib/stores/conversationInfo.svelte';
  import type { Agent, ContextUsage, Session, StepRun, Conversation, TaskDeliverableFreshness } from '$lib/types/api';
  import type { ConversationInfoTab } from '$lib/stores/conversationInfo.svelte';

  let {
    conversationId,
    sessionId = '',
    agent = null,
    agents = [],
    onInitialLoaded,
    composerFocusRequest = null,
    inspectorOpen = true,
    inspectorControlInHeader = false,
    inspectorAsRegion = false,
    onInspectorStateChange,
    timelineScope,
    stepRun = null,
    deliverableFreshness,
    readOnly = false,
    conversation = null,
    onSent,
    onCommandResponse,
    onRuntimeActiveChange,
    onDisplayedScopeChange,
    emptyLabel = 'Start the conversation.',
  } = $props<{
    conversationId: string;
    sessionId?: string;
    agent?: Agent | null;
    agents?: Agent[];
    onInitialLoaded?: (conversationId: string) => void | Promise<void>;
    composerFocusRequest?: string | null;
    inspectorOpen?: boolean;
    inspectorControlInHeader?: boolean;
    inspectorAsRegion?: boolean;
    onInspectorStateChange?: (open: boolean) => void;
    timelineScope?: TimelineScope;
    stepRun?: StepRun | null;
    deliverableFreshness?: Record<string, TaskDeliverableFreshness>;
    readOnly?: boolean;
    conversation?: Conversation | null;
    onSent?: () => void | Promise<void>;
    onCommandResponse?: (response: CommandV2Response) => void | Promise<void>;
    onRuntimeActiveChange?: (active: boolean) => void;
    onDisplayedScopeChange?: (scope: TimelineScope, sessionId: string) => void;
    emptyLabel?: string;
  }>();

  const NARROW_WINDOW_WIDTH = 820;
  const DEFAULT_INSPECTOR_WIDTH = 352;
  const LEGACY_DEFAULT_INSPECTOR_WIDTH = 400;
  const MIN_CHAT_WIDTH = 480;
  const INSPECTOR_STORAGE_KEY = 'cognis.dashboardConversationInspector.width.v1';
  type SelectedSession = {
    sessionId: string;
    conversationId: string;
    title: string;
    node: WorkstreamRef | null;
  };
  let sessionHistory = $state<(SelectedSession | null)[]>([]);
  let navigationGeneration = 0;
  let inspectorTab = $state<ConversationInfoTab>('overview');
  let inspector: SharedInspectorTabs | undefined = $state();
  let chat: CompactConversationChat | undefined = $state();
  let displayedRoot = $state<WorkstreamRef | null>(null);
  let displayedRootScopeKey = $state('');
  let graphRequest = 0;
  let managedConversation = $state<Conversation | null>(null);
  let managedBusy = $state<ManagedAction | null>(null);
  let managedError = $state('');
  let managedGeneration = 0;
  let managedRefresh = 0;

  let workspaceElement = $state<HTMLDivElement | null>(null);
  let narrowToggleContainer = $state<HTMLSpanElement | null>(null);
  let narrowInspectorElement = $state<HTMLElement | null>(null);
  let narrowLayout = $state(false);
  let containerWidth = $state(0);
  let inspectorWidth = $state(DEFAULT_INSPECTOR_WIDTH);
  let inspectorVisible = $state(true);
  let effectiveConversationId = $state('');
  let effectiveSessionId = $state('');
  let selectedSession = $state<SelectedSession | null>(null);
  let rootSessions = $state<Session[]>([]);
  let rootSessionsConversationId = $state('');
  let rootSessionsRequest = 0;
  let sessionDiagnostics = $state<FocusedSessionDiagnosticsState>({
    sessionId: null,
    contextUsage: null,
    freshness: 'unavailable',
  });
  // The root view's timeline already carries the active session's context
  // usage in its runtime overlay. It is shown when the measured session is the
  // displayed one; a selected child session, or a displayed session other than
  // the measured active one, uses the session-scoped diagnostics instead.
  let rootRuntimeScopeKey = $state<string | null>(null);
  let rootRuntimeLoadedScopeKey = $state<string | null>(null);
  let rootContextUsage = $state<{ scopeKey: string; usage: ContextUsage } | null>(null);
  const socketState = wsClient.state;
  let resizeCleanup: (() => void) | null = null;
  let resizeFrame: number | null = null;
  const scope = $derived(selectedSession
    ? selectedSession.node
      ? childViewScope(childViewForWorkstream(selectedSession.node, effectiveConversationId))
      : sessionTimelineScope(selectedSession.sessionId, selectedSession.conversationId)
    : timelineScope ?? conversationTimelineScope(effectiveConversationId));
  const selectedAgent = $derived(selectedSession?.node
    ? agents.find((item: Agent) => item.agent_id === selectedSession?.node?.agent_id) ?? null
    : agent);
  const canonicalRoot = $derived(displayedRootScopeKey === scope.key ? displayedRoot : null);
  const displayedSessionId = $derived(canonicalRoot?.session_id
    ?? selectedSession?.sessionId ?? (effectiveSessionId || conversation?.active_session_id || ''));
  $effect(() => { onDisplayedScopeChange?.(scope, displayedSessionId); });
  $effect(() => {
    void scope.key;
    displayedRoot = null;
    untrack(() => { void refreshDisplayedRoot(); });
  });
  async function refreshDisplayedRoot(): Promise<void> {
    const currentScope = scope;
    const request = ++graphRequest;
    try {
      const overview = await chatV2Api.activityOverview(currentScope);
      if (scope.key !== currentScope.key || request !== graphRequest) return;
      displayedRoot = overview.workstreams.find(node => node.key === node.root_key) ?? null;
      displayedRootScopeKey = currentScope.key;
    } catch {
      // Retain the selected session while graph metadata is unavailable.
    }
  }
  $effect(() => {
    const id = selectedSession?.node?.kind === 'managed' ? selectedSession.conversationId : null;
    managedGeneration += 1;
    managedConversation = null;
    managedError = '';
    managedBusy = null;
    if (!id) return;
    untrack(() => { void refreshManagedConversation(); });
  });

  async function refreshManagedConversation(): Promise<void> {
    const id = selectedSession?.node?.kind === 'managed' ? selectedSession.conversationId : null;
    if (!id || managedBusy) return;
    const generation = managedGeneration;
    const request = ++managedRefresh;
    try {
      const detail = await api.conversations.detail(id, { includeState: false });
      if (generation === managedGeneration && request === managedRefresh && !managedBusy) managedConversation = detail;
    } catch (error) {
      if (generation === managedGeneration && request === managedRefresh) managedError = error instanceof Error ? error.message : 'Could not load managed conversation.';
    }
  }

  async function managedAction(action: ManagedAction, payload?: Record<string, unknown>): Promise<void> {
    if (!managedConversation || managedBusy) return;
    const generation = managedGeneration;
    managedRefresh += 1;
    managedBusy = action;
    managedError = '';
    try {
      const result = await performManagedAction(managedConversation, action, payload);
      if (generation !== managedGeneration || !result) return;
      managedConversation = result.conversation;
      if (result.followUpConversationId) await goto(`/chat/${encodeURIComponent(result.followUpConversationId)}`);
    } catch (error) {
      if (generation === managedGeneration) managedError = error instanceof Error ? error.message : 'Managed action failed.';
    } finally {
      if (generation === managedGeneration) {
        managedBusy = null;
        void refreshManagedConversation();
      }
    }
  }
  const activeRootSessionIds = $derived(
    rootSessionsConversationId === effectiveConversationId
      ? activeRootSessionLineageIds(rootSessions, effectiveSessionId)
      : new Set<string>(),
  );
  const controllerSessionIds = $derived(selectedSession
    ? [
        displayedSessionId,
        ...(selectedSession.node?.backing_session_ids ?? []),
      ].filter(Boolean)
    : activeRootSessionIds.size > 0
      ? [...activeRootSessionIds]
      : [effectiveSessionId].filter(Boolean));
  const displayedControllerSessionIds = $derived(canonicalRoot?.backing_session_ids?.length
    ? canonicalRoot.backing_session_ids
    : controllerSessionIds);
  const diagnosticsScope = $derived(displayedSessionId
    ? sessionTimelineScope(
        displayedSessionId,
        selectedSession?.conversationId ?? effectiveConversationId,
      )
    : null);
  const inspectorIdBase = $derived(`dashboard-conversation-inspector-${effectiveConversationId}`);
  export function getInspectorState(): { open: boolean; controlsId: string } {
    return { open: inspectorVisible, controlsId: inspectorIdBase };
  }

  const focusedDiagnosticsController = new FocusedSessionDiagnosticsController(
    wsClient,
    (selectedScope, options) => chatV2Api.snapshot(selectedScope, options),
    (state) => { sessionDiagnostics = state; },
  );

  const timelineContextUsage = $derived(
    !selectedSession
      && rootContextUsage
      && rootContextUsage.scopeKey === scope.key
      && Boolean(displayedSessionId)
      && rootContextUsage.usage.session_id === displayedSessionId
      ? rootContextUsage.usage
      : null,
  );
  // The root runtime measures the conversation's active session. Without a
  // measurement it is still authoritative for that session: the session
  // snapshot reads the same runtime metadata, at the cost of a second full
  // timeline download.
  const rootRuntimeCoversDisplayedSession = $derived(
    !selectedSession
      && rootRuntimeLoadedScopeKey === scope.key
      && Boolean(displayedSessionId)
      && (rootContextUsage?.scopeKey === scope.key
        ? Boolean(timelineContextUsage)
        : displayedSessionId === (effectiveSessionId || conversation?.active_session_id || '')),
  );
  // Until the timeline's first load settles the inspector waits for it rather
  // than loading the same session separately.
  const sessionDiagnosticsNeeded = $derived(
    Boolean(selectedSession) || (rootRuntimeScopeKey === scope.key && !rootRuntimeCoversDisplayedSession),
  );

  const focusedDiagnostics = $derived.by((): FocusedSessionDiagnosticsState => {
    if (sessionDiagnosticsNeeded) return sessionDiagnostics;
    return {
      sessionId: displayedSessionId || null,
      contextUsage: timelineContextUsage,
      freshness: diagnosticsFreshness(timelineContextUsage, null, $socketState.status === 'connected'),
    };
  });

  function handleRootRuntime(runtime: RuntimeOverlaySnapshot | null): void {
    if (selectedSession) return;
    rootRuntimeScopeKey = scope.key;
    rootRuntimeLoadedScopeKey = runtime ? scope.key : null;
    // A failed or cleared timeline drops its measurement; an overlay without
    // usage keeps the last one, as the timeline's own merge does.
    if (!runtime) rootContextUsage = null;
    else if (runtime.context_usage) rootContextUsage = { scopeKey: scope.key, usage: runtime.context_usage };
  }

  $effect(() => {
    effectiveConversationId = conversationId;
    effectiveSessionId = sessionId;
    selectedSession = null;
    sessionHistory = [];
    navigationGeneration += 1;
    void timelineScope?.key;
  });

  $effect(() => {
    const currentConversationId = effectiveConversationId;
    const currentSessionId = effectiveSessionId;
    if (!currentConversationId) return;
    const request = ++rootSessionsRequest;
    void api.conversations.sessions(currentConversationId, {
      rootOnly: true,
      limit: 200,
      order: 'desc',
    }).then((sessions) => {
      if (
        request !== rootSessionsRequest
        || currentConversationId !== effectiveConversationId
        || currentSessionId !== effectiveSessionId
      ) return;
      rootSessions = sessions;
      rootSessionsConversationId = currentConversationId;
    }).catch(() => {
      if (
        request !== rootSessionsRequest
        || currentConversationId !== effectiveConversationId
        || currentSessionId !== effectiveSessionId
      ) return;
      rootSessions = [];
      rootSessionsConversationId = '';
    });
  });

  $effect(() => {
    focusedDiagnosticsController.select(
      sessionDiagnosticsNeeded ? diagnosticsScope : null,
      selectedSession?.node ?? null,
      inspectorVisible,
    );
  });

  function handleCommandResponse(response: CommandV2Response): void {
    if (typeof response.data?.conversation_id === 'string' && response.data.conversation_id) {
      effectiveConversationId = response.data.conversation_id;
    }
    if (typeof response.data?.session_id === 'string') effectiveSessionId = response.data.session_id;
    void onCommandResponse?.(response);
  }

  async function viewSession(selectedSessionId: string, node?: WorkstreamRef): Promise<void> {
    const generation = ++navigationGeneration;
    if (selectedSessionId === effectiveSessionId || (node && node.key === node.root_key)) {
      selectedSession = null;
      sessionHistory = [];
      return;
    }
    if (selectedSessionId === selectedSession?.sessionId) return;
    // Cards have only the session ID; resolve the same workstream the tree uses.
    if (!node) {
      try {
        const overview = await chatV2Api.activityOverview(scope);
        node = overview.workstreams.find(item => item.session_id === selectedSessionId);
      } catch {
        // The session endpoint retains ownership checks and actionable errors.
      }
      if (generation !== navigationGeneration) return;
    }
    sessionHistory = [...sessionHistory, selectedSession];
    selectedSession = {
      sessionId: selectedSessionId,
      conversationId: node?.conversation_id ?? effectiveConversationId,
      title: node?.title ?? `Session ${selectedSessionId.slice(0, 12)}`,
      node: node ?? null,
    };
  }
  provideChatNavigation(() => scope, viewSession);

  async function backToParent(): Promise<void> {
    const generation = ++navigationGeneration;
    const selected = selectedSession;
    if (selected?.node?.parent_key && selected.node.parent_key !== selected.node.root_key) {
      try {
        const overview = await chatV2Api.activityOverview(timelineScope ?? conversationTimelineScope(effectiveConversationId));
        if (generation !== navigationGeneration) return;
        const parent = overview.workstreams.find(item => item.key === selected.node?.parent_key);
        if (parent && parent.key !== parent.root_key) {
          selectedSession = { sessionId: parent.session_id, conversationId: parent.conversation_id ?? effectiveConversationId, title: parent.title, node: parent };
          sessionHistory = sessionHistory.slice(0, -1);
          return;
        }
      } catch {
        // Return through the locally retained trail when the tree is offline.
      }
      if (generation !== navigationGeneration) return;
    }
    selectedSession = sessionHistory.at(-1) ?? null;
    sessionHistory = sessionHistory.slice(0, -1);
  }

  function navigateToParentConversation(conversationId: string): boolean {
    const index = sessionHistory.map(session => session?.conversationId).lastIndexOf(conversationId);
    if (conversationId !== effectiveConversationId && index < 0) return false;
    navigationGeneration += 1;
    selectedSession = conversationId === effectiveConversationId ? null : sessionHistory[index];
    sessionHistory = conversationId === effectiveConversationId ? [] : sessionHistory.slice(0, index);
    return true;
  }

  async function openWork(category: WorkCategory): Promise<void> {
    inspectorTab = 'work';
    await toggleInspector(true);
    inspector?.openWork(category);
  }

  function clampInspectorWidth(width: number): number {
    const containerMaximum = containerWidth > 0
      ? Math.max(INSPECTOR_MIN_WIDTH, containerWidth - MIN_CHAT_WIDTH)
      : INSPECTOR_MAX_WIDTH;
    return Math.round(Math.max(
      INSPECTOR_MIN_WIDTH,
      Math.min(INSPECTOR_MAX_WIDTH, containerMaximum, width),
    ));
  }

  function setContainerWidth(width: number): void {
    containerWidth = width;
    const nextNarrowLayout = width < NARROW_WINDOW_WIDTH;
    if (nextNarrowLayout && !narrowLayout) setInspectorOpen(false);
    narrowLayout = nextNarrowLayout;
    if (!nextNarrowLayout) inspectorWidth = clampInspectorWidth(inspectorWidth);
  }

  function focusableInspectorElements(): HTMLElement[] {
    if (!narrowInspectorElement) return [];
    return [...narrowInspectorElement.querySelectorAll<HTMLElement>(
      'button:not([disabled]), a[href], input:not([disabled]), select:not([disabled]), textarea:not([disabled]), [tabindex]:not([tabindex="-1"])',
    )].filter((element) => !element.hasAttribute('hidden'));
  }

  function setInspectorOpen(open: boolean): void {
    if (inspectorVisible === open) return;
    inspectorVisible = open;
    onInspectorStateChange?.(open);
  }

  export async function toggleInspector(open?: boolean, restoreFocus = true): Promise<void> {
    const nextOpen = open ?? !inspectorVisible;
    setInspectorOpen(nextOpen);
    await tick();
    if (nextOpen && narrowLayout) {
      (focusableInspectorElements()[0] ?? narrowInspectorElement)?.focus({ preventScroll: true });
    } else if (!nextOpen && restoreFocus && !inspectorControlInHeader) {
      narrowToggleContainer?.querySelector<HTMLButtonElement>('button')?.focus({ preventScroll: true });
    }
  }

  function handleNarrowInspectorKeydown(event: KeyboardEvent): void {
    if (!narrowLayout || !inspectorVisible) return;
    if (event.key === 'Escape') {
      event.preventDefault();
      event.stopImmediatePropagation();
      void toggleInspector(false);
      return;
    }
    if (event.key !== 'Tab') return;
    const focusable = focusableInspectorElements();
    if (focusable.length === 0) {
      event.preventDefault();
      narrowInspectorElement?.focus({ preventScroll: true });
      return;
    }
    const first = focusable[0];
    const last = focusable[focusable.length - 1];
    if (event.shiftKey && document.activeElement === first) {
      event.preventDefault();
      last.focus();
    } else if (!event.shiftKey && document.activeElement === last) {
      event.preventDefault();
      first.focus();
    }
  }

  /**
   * True when unmounting this view loses no in-flight send or input. A selected
   * managed session keeps its unsaved instruction form only in component state.
   */
  export function canPark(): boolean {
    return !selectedSession && (chat?.canPark() ?? true);
  }

  export function handleEscape(): boolean {
    if (!narrowLayout || !inspectorVisible) return false;
    void toggleInspector(false, false);
    return true;
  }

  function cleanupResize(): void {
    if (resizeFrame !== null) cancelAnimationFrame(resizeFrame);
    resizeFrame = null;
    resizeCleanup?.();
    resizeCleanup = null;
  }

  function startResize(event: PointerEvent): void {
    if (event.button !== 0) return;
    const pointerId = event.pointerId;
    const startX = event.clientX;
    const startWidth = inspectorWidth;
    event.preventDefault();
    const move = (next: PointerEvent): void => {
      if (next.pointerId !== pointerId) return;
      if (resizeFrame !== null) cancelAnimationFrame(resizeFrame);
      resizeFrame = requestAnimationFrame(() => {
        inspectorWidth = clampInspectorWidth(startWidth + startX - next.clientX);
      });
    };
    const stop = (next: PointerEvent): void => {
      if (next.pointerId !== pointerId) return;
      const nextWidth = clampInspectorWidth(startWidth + startX - next.clientX);
      cleanupResize();
      inspectorWidth = nextWidth;
      try {
        window.localStorage.setItem(INSPECTOR_STORAGE_KEY, String(nextWidth));
      } catch {
        // Inspector width persistence is best effort.
      }
    };
    document.addEventListener('pointermove', move, true);
    document.addEventListener('pointerup', stop, true);
    document.addEventListener('pointercancel', stop, true);
    resizeCleanup = () => {
      document.removeEventListener('pointermove', move, true);
      document.removeEventListener('pointerup', stop, true);
      document.removeEventListener('pointercancel', stop, true);
    };
  }

  function resizeWithKeyboard(event: KeyboardEvent): void {
    const step = event.shiftKey ? 40 : 10;
    let next = inspectorWidth;
    if (event.key === 'ArrowLeft') next += step;
    else if (event.key === 'ArrowRight') next -= step;
    else if (event.key === 'Home') next = INSPECTOR_MIN_WIDTH;
    else if (event.key === 'End') next = INSPECTOR_MAX_WIDTH;
    else return;
    event.preventDefault();
    inspectorWidth = clampInspectorWidth(next);
    try {
      window.localStorage.setItem(INSPECTOR_STORAGE_KEY, String(inspectorWidth));
    } catch {
      // Inspector width persistence is best effort.
    }
  }

  onMount(() => {
    inspectorVisible = inspectorOpen;
    try {
      const savedWidth = Number.parseFloat(window.localStorage.getItem(INSPECTOR_STORAGE_KEY) ?? '');
      if (Number.isFinite(savedWidth)) {
        inspectorWidth = savedWidth === LEGACY_DEFAULT_INSPECTOR_WIDTH
          ? DEFAULT_INSPECTOR_WIDTH
          : clampInspectorWidth(savedWidth);
      }
    } catch {
      // Keep the default width when browser storage is unavailable.
    }
    const element = workspaceElement;
    if (!element) return;
    setContainerWidth(element.getBoundingClientRect().width);
    const observer = new ResizeObserver((entries) => {
      const width = entries[0]?.contentRect.width ?? element.getBoundingClientRect().width;
      setContainerWidth(width);
    });
    observer.observe(element);
    const unsubscribe = wsClient.subscribe(message => {
      if ('conversation_id' in message && message.conversation_id === scope.conversation_id
        && (['conversation_runtime_snapshot', 'conversation_state_delta', 'turn_started', 'turn_settled'].includes(message.type)
          || message.type === 'scope_invalidated'
            && ['chat_scope_changed', 'event_store_session_invalidated'].includes(message.reason))) {
        void refreshManagedConversation();
        void refreshDisplayedRoot();
      }
    });
    return () => { observer.disconnect(); unsubscribe(); };
  });

  onDestroy(() => {
    managedGeneration += 1;
    navigationGeneration += 1;
    cleanupResize();
    focusedDiagnosticsController.dispose();
  });
</script>

<div
  bind:this={workspaceElement}
  class="flex min-h-0 flex-1 flex-col"
  data-layout={narrowLayout ? 'narrow' : 'wide'}
  data-testid="conversation-modal-workspace"
>
  {#if !inspectorControlInHeader}
  <div class="flex shrink-0 items-center justify-end border-b border-separator px-3 py-2" data-testid="conversation-mobile-inspector-control">
    <span bind:this={narrowToggleContainer} data-dashboard-conversation-inspector-toggle>
      <SessionDetailsButton
        open={inspectorVisible}
        ariaControls={inspectorIdBase}
        testId={`${inspectorIdBase}-mobile-toggle`}
        onclick={() => { void toggleInspector(); }}
      />
    </span>
  </div>
  {/if}
  <div class="relative flex min-h-0 flex-1">
    <div
      class="flex min-w-0 flex-1 flex-col overflow-hidden"
      class:invisible={narrowLayout && inspectorVisible}
      data-testid="dashboard-conversation-chat"
      inert={narrowLayout && inspectorVisible}
      aria-hidden={narrowLayout && inspectorVisible}
    >
      {#if selectedSession}
        <div class="flex min-h-11 shrink-0 items-center gap-2 border-b border-separator px-3" data-testid="dashboard-conversation-session-header">
          <ParentChatLink conversationId={sessionHistory.at(-1)?.conversationId ?? effectiveConversationId} onBack={() => { void backToParent(); }} />
          <span class="min-w-0 truncate text-xs font-medium text-foreground">{selectedSession.title}</span>
        </div>
      {/if}
      <div class="min-h-0 flex-1">
      <CompactConversationChat
        bind:this={chat}
        onRuntimeChange={handleRootRuntime}
        {composerFocusRequest}
        conversationId={scope.conversation_id ?? effectiveConversationId}
        timelineScope={scope}
        controllerSessionIds={displayedControllerSessionIds}
        agent={selectedAgent}
        {conversation}
        readOnly={readOnly || Boolean(selectedSession)}
        showLiveIndicator={selectedSession?.node?.kind !== 'managed'}
        stepRun={selectedSession ? null : stepRun}
        {deliverableFreshness}
        {emptyLabel}
        embedded
        initialAutoTail
        onCommandResponse={handleCommandResponse}
        onInitialLoaded={() => onInitialLoaded?.(effectiveConversationId)}
        onViewSession={viewSession}
        onOpenWork={openWork}
        {onSent}
        onRuntimeActiveChange={(active) => {
          onRuntimeActiveChange?.(active);
          void refreshManagedConversation();
          void refreshDisplayedRoot();
        }}
      />
      </div>
      {#if selectedSession?.node?.kind === 'managed' && managedConversation}
        <div class="shrink-0 p-3">
          <ManagedConversationControls conversation={managedConversation} busy={managedBusy} error={managedError}
            onNavigateParent={navigateToParentConversation}
            onStop={() => { void managedAction('stop'); }}
             onSend={(message) => { void managedAction('send', { message }); }}
             onTerminate={() => { void managedAction('close'); }}
            onTakeControl={() => { void managedAction('take-control'); }} />
        </div>
      {:else if managedError}
        <p role="alert" class="shrink-0 px-3 py-2 text-xs text-danger">{managedError}</p>
      {/if}
    </div>
    {#if narrowLayout && inspectorVisible}
      <button
        aria-label="Close conversation inspector"
        class="absolute inset-0 z-10 h-full w-full appearance-none border-0 bg-scrim/35 p-0 backdrop-blur-[1px]"
        type="button"
        onclick={() => { void toggleInspector(false); }}
      ></button>
      <div
        bind:this={narrowInspectorElement}
        id={inspectorIdBase}
        class="absolute inset-0 z-20 isolate w-full overflow-y-auto bg-canvas p-4"
        data-testid={`${inspectorIdBase}-mobile`}
        data-dashboard-conversation-inspector-overlay
        role={inspectorAsRegion ? 'region' : 'dialog'}
        aria-label="Conversation inspector"
        aria-modal={inspectorAsRegion ? undefined : 'false'}
        tabindex="-1"
        onkeydown={handleNarrowInspectorKeydown}
      >
        <SharedInspectorTabs
          bind:this={inspector}
          bind:activeTab={inspectorTab}
          {scope}
          sessionId={displayedSessionId}
          {agents}
          initialTab="overview"
          testIdPrefix={inspectorIdBase}
          onViewSession={viewSession}
          contextUsage={focusedDiagnostics.contextUsage}
          diagnosticsFreshness={focusedDiagnostics.freshness}
        />
      </div>
    {/if}
    {#if !narrowLayout && inspectorVisible}
      <aside
        id={inspectorIdBase}
        class="relative shrink-0 overflow-y-auto border-l border-separator p-4"
        style={`width:${inspectorWidth}px`}
        data-testid={`${inspectorIdBase}-desktop`}
      >
        <!-- svelte-ignore a11y_no_noninteractive_tabindex, a11y_no_noninteractive_element_interactions -->
        <div
          role="separator"
          tabindex="0"
          aria-label="Resize conversation inspector"
          aria-orientation="vertical"
          aria-valuemin={INSPECTOR_MIN_WIDTH}
          aria-valuemax={INSPECTOR_MAX_WIDTH}
          aria-valuenow={inspectorWidth}
          aria-valuetext={`${inspectorWidth} pixels wide`}
          class="touch-resize-handle touch-resize-handle--left absolute -left-1 top-0 z-20 h-full w-2 cursor-col-resize touch-none focus-visible:bg-accent-subtle"
          data-testid={`${inspectorIdBase}-desktop-resizer`}
          onpointerdown={startResize}
          onkeydown={resizeWithKeyboard}
        ></div>
        <SharedInspectorTabs
          bind:this={inspector}
          bind:activeTab={inspectorTab}
          {scope}
          sessionId={displayedSessionId}
          {agents}
          initialTab="overview"
          testIdPrefix={inspectorIdBase}
          onViewSession={viewSession}
          contextUsage={focusedDiagnostics.contextUsage}
          diagnosticsFreshness={focusedDiagnostics.freshness}
        />
      </aside>
    {/if}
  </div>
</div>
