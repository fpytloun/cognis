import { expect, it } from 'vitest';
import { projectRealtimeLoads } from './realtime';

const loads = (event: Record<string, unknown>) => [...projectRealtimeLoads(event as never, 'proj_a')].sort();
const everything = ['activity', 'conversations', 'schedules', 'tasks'];

it('ignores changes that name another project', () => {
  expect(loads({ type: 'sidebar_conversation_upsert', conversation_id: 'conv_b',
    conversation: { conversation_id: 'conv_b', project_id: 'proj_b' } })).toEqual([]);
  expect(loads({ type: 'conversation_updated', conversation_id: 'conv_b', project_id: 'proj_b' })).toEqual([]);
});

it('reloads the project for its own and for unattributed changes', () => {
  expect(loads({ type: 'sidebar_conversation_upsert', conversation_id: 'conv_a',
    conversation: { conversation_id: 'conv_a', project_id: 'proj_a' } })).toEqual(everything);
  // A chat hidden by the agent filter or not yet paged in can still produce project files.
  expect(loads({ type: 'turn_settled', conversation_id: 'conv_unloaded' })).toEqual(everything);
  expect(loads({ type: 'scope_invalidated', reason: 'task_progress_changed', task_id: 'task_x' })).toEqual(everything);
});

it('never reloads lists for streaming or Work topology pushes', () => {
  expect(loads({ type: 'conversation_runtime_snapshot', conversation_id: 'conv_a' })).toEqual([]);
  expect(loads({ type: 'work_invalidated', work_scope_key: '*' })).toEqual([]);
});
