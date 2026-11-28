import type { NormalizedSource } from './evidence-helpers';
import { safeSourceUrl } from './publication';

export type SourceKind = 'github_pr' | 'github_issue' | 'github' | 'email' | 'slack' | 'artifact' | 'conversation' | 'web';

const LABELS: Record<SourceKind, string> = {
  github_pr: 'GitHub PR', github_issue: 'GitHub issue', github: 'GitHub', email: 'Email',
  slack: 'Slack', artifact: 'Artifact', conversation: 'Conversation', web: 'Web',
};

const AUTHORED: Record<string, SourceKind> = {
  pr: 'github_pr', pull_request: 'github_pr', github_pr: 'github_pr', issue: 'github_issue', github_issue: 'github_issue',
  github: 'github', mail: 'email', email: 'email', message: 'email', slack: 'slack',
  artifact: 'artifact', document: 'artifact', deliverable: 'artifact', file: 'artifact',
  conversation: 'conversation', chat: 'conversation', thread: 'conversation', web: 'web',
};

function parse(source: NormalizedSource): URL | null {
  try { return new URL(safeSourceUrl(source)); } catch { return null; }
}

function sameOrigin(url: URL): boolean {
  return typeof window !== 'undefined' && url.origin === window.location.origin;
}

/** Where the link goes: the destination host, or the app name for same-origin links. */
export function sourceHost(source: NormalizedSource): string {
  const url = parse(source);
  if (!url) return source.publisher;
  if (url.protocol === 'mailto:') return url.pathname;
  if (sameOrigin(url)) return 'Cognis';
  return url.hostname.replace(/^www\./, '');
}

/** An authored `type`/`kind` wins; otherwise the kind is inferred from the destination. */
export function sourceKind(source: NormalizedSource): { kind: SourceKind; label: string } {
  const authored = String(source.raw.type ?? source.raw.kind ?? '').toLowerCase().replace(/[\s-]+/g, '_');
  let kind: SourceKind | undefined = AUTHORED[authored];
  const url = kind ? null : parse(source);
  if (url) {
    const host = url.hostname;
    if (url.protocol === 'mailto:' || /(^|\.)(mail\.google\.com|outlook\.(live|office)\.com)$/.test(host)) kind = 'email';
    else if (host === 'github.com' || host.endsWith('.github.com')) {
      kind = /\/pull\/\d+/.test(url.pathname) ? 'github_pr' : /\/issues\/\d+/.test(url.pathname) ? 'github_issue' : 'github';
    } else if (host.endsWith('slack.com')) kind = 'slack';
    else if (sameOrigin(url)) {
      kind = /^\/(?:chat|conversations?)\b/.test(url.pathname) ? 'conversation'
        : /^\/(?:library|artifacts?|deliverables?)\b/.test(url.pathname) ? 'artifact' : 'web';
    }
  }
  kind ??= 'web';
  return { kind, label: LABELS[kind] };
}
