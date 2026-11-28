import type { LibraryItem } from '../src/lib/library';

const OWNER = 'owner@cognis.test';
const DAY = 24 * 3600 * 1000;

/** The newest run of every schedule: today at 08:00 local time. */
export const newestRun = (() => { const at = new Date(); at.setHours(8, 0, 0, 0); return at; })();
export const daysBefore = (days: number) => new Date(newestRun.getTime() - days * DAY);

type Fixture = LibraryItem & { schedule_id?: string };

function file(id: string, title: string, at: Date, source: Partial<Fixture>): Fixture {
  return {
    id, title, kind: 'artifact', format: 'text/markdown', owner_email: OWNER,
    agent_id: 'agent-homelab', agent_name: 'Riker', agent_avatar_url: null,
    project_avatar_url: null, project_icon: 'house', project_color: '#5b7fd1', sharing: [],
    project_id: 'homelab', project_name: 'Homelab',
    conversation_id: null, conversation_title: null, task_id: null, task_title: null,
    lineage_id: id, revision: 1, created_at: at.toISOString(), updated_at: at.toISOString(),
    size_bytes: 2048, status: 'attached', origin: 'agent', is_readonly: false, ...source,
  };
}

function run(schedule: string | undefined, task: string, title: string, number: number, at: Date, files: number): Fixture[] {
  return Array.from({ length: files }, (_, index) => file(`art_${task}_${index}`, `${title} report.md`, new Date(at.getTime() + index * 60_000), {
    task_id: task, task_title: title, source_id: `task:${task}`, source_title: `Task: ${title}`, run_at: at.toISOString(),
    ...(schedule ? { schedule_id: schedule } : {}),
  }));
}

/** 40 runs of one schedule (every tenth produced two files), 3 single-file runs of another and a few conversations. */
export const runsCatalog: LibraryItem[] = [
  ...Array.from({ length: 40 }, (_, index) => run('hl-watch', `task-watch-${index}`, 'Homelab watch', index, daysBefore(index), index % 10 === 0 ? 2 : 1)).flat(),
  ...Array.from({ length: 3 }, (_, index) => run('hl-operator', `task-operator-${index}`, 'Homelab operator', index, daysBefore(index * 2), 1)).flat(),
  ...['Release planning', 'Product design'].flatMap((title, index) => [0, 1].map((n) => file(`art_chat_${index}_${n}`, `${title} notes ${n}.md`, daysBefore(index + 1), {
    conversation_id: `conv-${index}`, conversation_title: title, source_id: `conv-${index}`, source_title: title,
  }))),
  file('art_cognis_1', 'Cognis roadmap.md', daysBefore(3), {
    project_id: 'cognis', project_name: 'Cognis', conversation_id: 'conv-cognis', conversation_title: 'Roadmap', source_id: 'conv-cognis', source_title: 'Roadmap',
  }),
];
