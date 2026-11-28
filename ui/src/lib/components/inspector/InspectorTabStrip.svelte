<script lang="ts">
  import AccessibleTabs from '$lib/components/ui/AccessibleTabs.svelte';
  import { usageAnalyticsEnabled } from '$lib/system';
  import type { ConversationInfoTab } from '$lib/stores/conversationInfo.svelte';

  // The inspector's tab header. The chat page renders it alone, without the inspector panels.
  let { activeTab, idPrefix, testIdPrefix, onChange }: {
    activeTab: ConversationInfoTab;
    idPrefix: string;
    testIdPrefix: string;
    onChange: (tab: ConversationInfoTab) => void;
  } = $props();
</script>

<AccessibleTabs
  tabs={[{ id: 'overview', label: 'Overview' }, { id: 'work', label: 'Work' }, { id: 'session', label: 'Session' }, ...($usageAnalyticsEnabled ? [{ id: 'usage', label: 'Usage' }] : [])]}
  activeId={activeTab === 'usage' && !$usageAnalyticsEnabled ? 'overview' : activeTab}
  {idPrefix}
  ariaLabel="Session inspector"
  edgeFade={false}
  divider={false}
  onChange={(id) => onChange(id as ConversationInfoTab)}
  {testIdPrefix}
/>
