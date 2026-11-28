<script lang="ts">
  import { conversationHref } from './actions';
  export let conversationId: string;
</script>

<a class="action-conversation-link text-sm text-accent hover:underline focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-accent rounded-md"
  href={conversationHref(conversationId)} target="_blank" rel="noopener">Open conversation <span aria-hidden="true">↗</span></a>
