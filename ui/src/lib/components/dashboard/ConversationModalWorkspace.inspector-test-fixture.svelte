<script lang="ts">
  let {
    testIdPrefix,
    contextUsage = null,
  }: { testIdPrefix: string; contextUsage?: { used_tokens?: number } | null } = $props();
</script>

<div data-testid={`${testIdPrefix}-content`}>Inspector</div>
<span data-testid={`${testIdPrefix}-context-tokens`}>{contextUsage?.used_tokens ?? ''}</span>
