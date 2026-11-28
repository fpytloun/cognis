/** Admin "delete user data": readable labels for the server's per-kind counts. */

export interface UserDataDeleteResult {
  email: string;
  deleted: Record<string, number>;
}

const BLOCKING_LABELS: Record<string, string> = {
  owned_projects: 'Projects they own',
  project_memberships: 'Project memberships',
  project_grants: 'People invited to their projects',
  project_artifacts: 'Files in projects',
  project_deliverables: 'Documents in projects',
  project_document_drafts: 'Drafts in projects',
  project_feedback_subjects: 'Commented documents in projects',
  project_video_jobs: 'Videos in projects',
  project_conversations: 'Conversations in projects',
  project_tasks: 'Tasks in projects',
  project_schedules: 'Schedules in projects',
  project_agents: 'Agents assigned to projects',
  project_knowledgebases: 'Knowledgebases assigned to projects',
  project_workflows: 'Workflows assigned to projects',
  document_grants: 'Documents shared with people',
  agent_grants: 'Agent shares',
  knowledgebase_grants: 'Knowledgebase shares',
  artifact_agent_grants: 'Files granted to other owners’ agents',
  knowledgebase_documents: 'Files in other people’s knowledgebases',
  feedback_grants: 'Comment access granted to people',
  attributed_records: 'Records other people still need',
  other_users_records: 'Other people’s records attached to their content',
};

export interface CountRow {
  key: string;
  label: string;
  count: number;
}

function humanize(key: string): string {
  const text = key.replace(/_/g, ' ');
  return text.charAt(0).toUpperCase() + text.slice(1);
}

/** Blocking kinds from a 409 `user_data_shared`, largest first. */
export function blockingRows(details: Record<string, unknown> | null | undefined): CountRow[] {
  const blocking = details?.blocking;
  if (!blocking || typeof blocking !== 'object') return [];
  return countRows(blocking as Record<string, unknown>, (key) => BLOCKING_LABELS[key] ?? humanize(key));
}

/** Deleted rows per table, largest first. */
export function deletedRows(deleted: Record<string, number>): CountRow[] {
  return countRows(deleted, humanize);
}

function countRows(source: Record<string, unknown>, label: (key: string) => string): CountRow[] {
  return Object.entries(source)
    .filter((entry): entry is [string, number] => typeof entry[1] === 'number' && entry[1] > 0)
    .map(([key, count]) => ({ key, label: label(key), count }))
    .sort((a, b) => b.count - a.count || a.label.localeCompare(b.label));
}
