<script lang="ts">
  import WorkspaceWindow from './WorkspaceWindow.svelte';
  import HostedLiveReporter from './HostedLiveReporter.test-fixture.svelte';
  import type { WorkspaceManager, WorkspaceWindowState } from '$lib/dashboard/workspace';

  let { window, manager, badge, onLive, onToggleInspector, inspectorExpanded = false } = $props<{
    window: WorkspaceWindowState;
    manager: WorkspaceManager;
    badge: 'stale' | 'error' | null;
    onLive: () => void;
    onToggleInspector: () => void;
    inspectorExpanded?: boolean;
  }>();
</script>

<WorkspaceWindow {window} {manager} inspectorName="document sidebar" {inspectorExpanded} {onToggleInspector}>
  {#snippet children()}
    <HostedLiveReporter {badge} {onLive} />
  {/snippet}
</WorkspaceWindow>
