<script lang="ts">
  let { shareToken = '' }: { shareToken?: string } = $props();
</script>
<p data-testid="public-feedback-host">{shareToken}</p>
