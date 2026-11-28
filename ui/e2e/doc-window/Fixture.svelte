<script lang="ts">
  import WorkspaceLayer from '../../src/lib/components/dashboard/WorkspaceLayer.svelte';
  import { WorkspaceManager } from '../../src/lib/dashboard/workspace';

  const device = new URLSearchParams(location.search).get('device') === 'tablet' ? 'tablet' : 'desktop';
  const manager = new WorkspaceManager(device, { x: 0, y: 0, width: window.innerWidth, height: window.innerHeight - 56 });
  manager.open({ kind: 'artifact', entityId: 'art_notes', title: 'Notes', canonicalHref: '/library/artifact/art_notes' });
  // `status: 'buffered'` is the deliverable lifecycle value the palette hands to the launcher.
  manager.open({ kind: 'deliverable', entityId: 'dlv_kava', title: 'Káva', status: 'buffered', canonicalHref: '/library/deliverable/dlv_kava' });
  (window as unknown as { __manager: WorkspaceManager }).__manager = manager;
</script>

<WorkspaceLayer {manager} deviceClass={device} />
