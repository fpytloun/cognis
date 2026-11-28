import type { ContextUsage, PromptCacheUsage } from '$lib/types/api';

export interface ContextThreshold {
  id: 'turn_start_target' | 'within_turn_target' | 'compaction' | 'trigger' | 'budget';
  label: string;
  tokens: number;
  /** Upper end of a range marker (the two compaction points). */
  endTokens?: number;
  /** Position on a bar whose full width is the model's context window. */
  percent: number;
  endPercent?: number;
  /** Share of the prompt budget, as in the policy constants. */
  budgetPercent: number;
  endBudgetPercent?: number;
}

/**
 * Thresholds of the projection policy, ordered along the context window.
 *
 * Returns an empty list while the policy is not known yet, for example for a
 * usage snapshot cached before the policy existed; callers show that instead
 * of an incomplete scale.
 */
export function contextThresholds(usage: ContextUsage | null | undefined): ContextThreshold[] {
  const policy = usage?.context_projection_policy;
  const windowTokens = usage?.max_context_tokens ?? 0;
  if (!policy || windowTokens <= 0 || policy.available_prompt_tokens <= 0) return [];
  const budget = policy.available_prompt_tokens;
  const at = (tokens: number) => Math.min(100, (tokens / windowTokens) * 100);
  const ofBudget = (tokens: number) => (tokens / budget) * 100;
  const point = (
    id: ContextThreshold['id'],
    label: string,
    tokens: number,
  ): ContextThreshold => ({ id, label, tokens, percent: at(tokens), budgetPercent: ofBudget(tokens) });
  return [
    point('turn_start_target', 'Turn-start projection target', policy.cross_turn_target_tokens),
    point('within_turn_target', 'Within-turn projection target', policy.within_turn_target_tokens),
    {
      ...point('compaction', 'Compaction point', policy.cross_turn_exhaustion_tokens),
      endTokens: policy.within_turn_exhaustion_tokens,
      endPercent: at(policy.within_turn_exhaustion_tokens),
      endBudgetPercent: ofBudget(policy.within_turn_exhaustion_tokens),
    },
    point('trigger', 'Projection trigger', policy.trigger_tokens),
    point('budget', 'Prompt budget', budget),
  ];
}

const SENTENCES: Record<ContextThreshold['id'], (threshold: ContextThreshold) => string> = {
  turn_start_target: (t) =>
    `A projection at turn start or after a cold cache reduces the prompt to this size (${t.budgetPercent.toFixed(0)}% of the budget).`,
  within_turn_target: (t) =>
    `A projection within a turn reduces the prompt to this size (${t.budgetPercent.toFixed(0)}% of the budget).`,
  compaction: () => 'Compaction runs only if a projection leaves the prompt above this point.',
  trigger: () => 'At this size the oldest tool results are projected down to the target for the current phase.',
  budget: () => 'The most prompt the model can take in this session.',
};

/** Tooltip and accessible label text of one threshold marker; a range is measured from its lower end. */
export function describeThreshold(threshold: ContextThreshold, promptTokens: number): string {
  const share = threshold.endBudgetPercent == null
    ? `${threshold.budgetPercent.toFixed(0)}%`
    : `${threshold.budgetPercent.toFixed(1)}–${threshold.endBudgetPercent.toFixed(1)}%`;
  const tokens = threshold.endTokens == null
    ? threshold.tokens.toLocaleString()
    : `${threshold.tokens.toLocaleString()}–${threshold.endTokens.toLocaleString()}`;
  const delta = promptTokens - threshold.tokens;
  const away = delta === 0
    ? 'The prompt is exactly at this point.'
    : `${Math.abs(delta).toLocaleString()} tokens ${delta < 0 ? 'below' : 'above'} this point.`;
  return [
    threshold.label,
    `${tokens} tokens · ${share} of budget`,
    SENTENCES[threshold.id](threshold),
    `Current prompt: ${promptTokens.toLocaleString()} tokens, ${away}`,
  ].join('\n');
}

export type PromptCacheView =
  | { kind: 'unknown' }
  | { kind: 'provider_managed'; keepaliveActive: boolean }
  | {
      kind: 'explicit';
      state: 'warm' | 'expiring_soon' | 'cold' | 'not_cached' | 'unknown';
      keepaliveActive: boolean;
      ttlSeconds: number | null;
      confirmedAt: number | null;
      coldAfter: number | null;
      /** Seconds until the cache is certainly cold; 0 once it is. */
      remainingSeconds: number | null;
      /** Share of the TTL window still left, 0..1, for the draining chart. */
      remainingFraction: number | null;
    };

/**
 * Advance the server's cache state to the client's clock.
 *
 * The server reports the boundaries it judged with; ``elapsedSeconds`` is the
 * time since that snapshot was received. Only the clock moves here, never the
 * rule.
 */
export function promptCacheView(cache: PromptCacheUsage | null | undefined, elapsedSeconds: number): PromptCacheView {
  if (!cache) return { kind: 'unknown' };
  if (cache.mode === 'provider_managed') return { kind: 'provider_managed', keepaliveActive: cache.keepalive_active };
  const now = cache.evaluated_at + Math.max(0, elapsedSeconds);
  const coldAfter = cache.cold_after ?? null;
  const ttl = cache.ttl_seconds ?? null;
  let state = cache.state;
  if (coldAfter != null && (state === 'warm' || state === 'expiring_soon' || state === 'cold')) {
    if (now > coldAfter) state = 'cold';
    else if (cache.expiring_soon_after != null && now > cache.expiring_soon_after) state = 'expiring_soon';
    else state = 'warm';
  }
  const remaining = coldAfter == null ? null : Math.max(0, coldAfter - now);
  const span = coldAfter != null && cache.confirmed_at != null ? coldAfter - cache.confirmed_at : null;
  return {
    kind: 'explicit',
    state,
    keepaliveActive: cache.keepalive_active,
    ttlSeconds: ttl,
    confirmedAt: cache.confirmed_at ?? null,
    coldAfter,
    remainingSeconds: remaining,
    remainingFraction: remaining != null && span && span > 0 ? Math.min(1, remaining / span) : null,
  };
}

/** What the next turn does about context size when the cache is cold. */
export function coldCacheConsequence(usage: ContextUsage | null | undefined): string | null {
  const target = usage?.context_projection_policy?.cross_turn_target_tokens;
  if (target == null || !usage) return null;
  return usage.prompt_tokens > target
    ? 'Next turn starts with projection to 25%'
    : 'No projection needed';
}

export function formatDuration(seconds: number): string {
  const total = Math.max(0, Math.round(seconds));
  const minutes = Math.floor(total / 60);
  const rest = total % 60;
  if (minutes >= 60) return `${Math.floor(minutes / 60)} h ${minutes % 60} min`;
  return minutes > 0 ? `${minutes}:${String(rest).padStart(2, '0')}` : `${rest} s`;
}
