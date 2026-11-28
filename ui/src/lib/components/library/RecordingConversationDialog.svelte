<script lang="ts">
  import { goto } from '$app/navigation';
  import { api } from '$lib/api/client';
  import { preferredNewChatAgentId } from '$lib/chat/new-chat-agent';
  import { newStartAttempt, startSeededConversation } from '$lib/chat/start-conversation';
  import NewChatModal from '$lib/components/NewChatModal.svelte';
  import type { Agent, AttachmentRef, Project, RecordingView } from '$lib/types/api';

  let { recording, sizeBytes, onClose }: { recording: RecordingView; sizeBytes: number; onClose: () => void } = $props();

  let agents = $state<Agent[]>([]);
  let projects = $state<Project[]>([]);
  let agentId = $state('');
  let profileId = $state('');
  let profileMode = $state<'auto' | 'default' | null>(null);
  let projectId = $state('');
  let message = $state('');
  let busy = $state(false);
  let error = $state('');
  // Kept across retries: a retry must not create a second chat or message.
  let attempt = newStartAttempt();

  $effect(() => {
    let cancelled = false;
    void Promise.all([api.agents.listAll(), api.projects.list().catch(() => [] as Project[])]).then(([a, p]) => {
      if (cancelled) return;
      agents = a; projects = p;
      agentId = preferredNewChatAgentId(a, []);
    }).catch((caught) => { if (!cancelled) error = caught instanceof Error ? caught.message : 'Agents could not be loaded.'; });
    return () => { cancelled = true; };
  });

  async function start() {
    // One create in flight at a time; a second one could make a second chat.
    if (busy) return;
    busy = true; error = '';
    const attachment: AttachmentRef = {
      artifact_id: recording.recording_id, kind: 'recording', mime_type: 'application/vnd.cognis.recording+json',
      filename: recording.title || 'Recording', size_bytes: sizeBytes,
    };
    try {
      const conversationId = await startSeededConversation(
        { agentId, agentProfileId: profileId, agentProfileMode: profileMode, projectId },
        { message, attachments: [attachment] }, attempt,
      );
      await goto(`/chat/${conversationId}`);
    } catch (caught) {
      error = caught instanceof Error ? caught.message : 'Could not start the conversation.';
      busy = false;
    }
  }
</script>

<NewChatModal
  {agents} {projects}
  bind:selectedAgentId={agentId}
  bind:selectedAgentProfileId={profileId}
  bind:selectedAgentProfileMode={profileMode}
  bind:selectedProjectId={projectId}
  bind:message
  withMessage
  title="Discuss this recording"
  description="The agent gets the transcript. Add a message to send it now, or leave it empty to write it in the chat."
  confirmLabel={message.trim() ? 'Start and send' : 'Start conversation'}
  {busy} {error}
  oncancel={() => { if (!busy) onClose(); }}
  onconfirm={() => void start()}
/>
