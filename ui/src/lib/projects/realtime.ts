import { dashboardRealtimeLoads, type DashboardRealtimeEvent } from '$lib/dashboard/realtime';

export type ProjectRealtimeLoad = 'conversations' | 'tasks' | 'schedules' | 'activity';

const ALL: readonly ProjectRealtimeLoad[] = ['conversations', 'tasks', 'schedules', 'activity'];

function text(value: unknown): string | null {
  return typeof value === 'string' && value ? value : null;
}

/**
 * The project sections one server event can change. An event that names
 * another project is ignored; any other list-visible change reloads every
 * section, because task progress renames chats and chats produce files.
 * Streaming and Work topology pushes never reload project lists; background
 * work has its own shared read.
 */
export function projectRealtimeLoads(event: DashboardRealtimeEvent, projectId: string): Set<ProjectRealtimeLoad> {
  if (!dashboardRealtimeLoads(event.type, event.reason).length) return new Set();
  const nested = event.conversation && typeof event.conversation === 'object'
    ? event.conversation as Record<string, unknown>
    : {};
  const eventProject = text(event.project_id) ?? text(nested.project_id);
  return new Set(eventProject && eventProject !== projectId ? [] : ALL);
}
