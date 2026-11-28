import { cleanup, fireEvent, render, screen } from '@testing-library/svelte';
import { afterEach, describe, expect, it, vi } from 'vitest';
import type { ContextUsage } from '$lib/types/api';
import ContextUsageBar from './ContextUsageBar.svelte';
import PromptCacheStatus from './PromptCacheStatus.svelte';

// Opus with a 1M window: budget 839,232 tokens; 25/35/85% of it and the
// compaction points three quarters of the way from each target to the trigger.
function opusUsage(overrides: Partial<ContextUsage> = {}): ContextUsage {
  return {
    prompt_tokens: 625_520,
    max_context_tokens: 1_000_000,
    available_prompt_tokens: 839_232,
    percentage: 62.6,
    model: 'claude-opus-5-5',
    context_projection_policy: {
      available_prompt_tokens: 839_232,
      trigger_tokens: 713_347,
      cross_turn_target_tokens: 209_808,
      within_turn_target_tokens: 293_731,
      cross_turn_exhaustion_tokens: 587_462,
      within_turn_exhaustion_tokens: 608_443,
    },
    ...overrides,
  } as ContextUsage;
}

afterEach(() => {
  cleanup();
  vi.useRealTimers();
});

describe('ContextUsageBar', () => {
  it('draws each threshold at its share of the context window', () => {
    render(ContextUsageBar, { usage: opusUsage(), testId: 'bar' });

    const left = (id: string) => screen.getByTestId(`bar-marker-${id}`).parentElement?.parentElement?.style.left;
    // Hit areas are 24 px wide and centred on the threshold.
    expect(left('turn_start_target')).toBe('calc(20.9808% - 12px)');
    expect(left('within_turn_target')).toBe('calc(29.3731% - 12px)');
    expect(left('trigger')).toBe('calc(71.3347% - 12px)');
    expect(left('budget')).toBe('calc(83.9232% - 12px)');
    expect(screen.queryByText('P')).toBeNull();
    expect(screen.getByTestId('bar')).toHaveAttribute('aria-valuenow', '62.552');
  });

  it('explains a marker in a tooltip with its distance from the current prompt', async () => {
    render(ContextUsageBar, { usage: opusUsage(), testId: 'bar' });

    await fireEvent.focusIn(screen.getByTestId('bar-marker-trigger'));

    const tooltip = screen.getByRole('tooltip');
    expect(tooltip).toHaveTextContent('Projection trigger');
    expect(tooltip).toHaveTextContent('713,347 tokens · 85% of budget');
    expect(tooltip).toHaveTextContent('the oldest tool results are projected down');
    // 713,347 - 625,520
    expect(tooltip).toHaveTextContent('87,827 tokens below this point.');
  });

  it('describes the compaction point as a range', async () => {
    render(ContextUsageBar, { usage: opusUsage(), testId: 'bar' });

    await fireEvent.focusIn(screen.getByTestId('bar-marker-compaction'));

    expect(screen.getByRole('tooltip')).toHaveTextContent('587,462–608,443 tokens · 70.0–72.5% of budget');
  });

  it('shows thresholds as not yet known for a usage snapshot cached before the policy', () => {
    const stale = opusUsage();
    delete (stale as Partial<ContextUsage>).context_projection_policy;

    render(ContextUsageBar, { usage: stale, testId: 'bar' });

    expect(screen.getByTestId('bar-thresholds-pending')).toHaveTextContent('Projection thresholds not yet known.');
    expect(screen.queryByTestId('bar-marker-trigger')).toBeNull();
    expect(screen.queryByText(/Unknown/)).toBeNull();
  });
});

describe('PromptCacheStatus', () => {
  it('counts down and turns cold at the server boundary', async () => {
    vi.useFakeTimers();
    const usage = opusUsage({
      prompt_cache: {
        mode: 'explicit',
        state: 'warm',
        keepalive_active: false,
        evaluated_at: 1_000,
        source: 'observation',
        ttl_seconds: 300,
        confirmed_at: 1_000 - 100,
        cold_after: 1_000 + 260,
        expiring_soon_after: 1_000 + 200,
      },
    });
    render(PromptCacheStatus, { usage });

    expect(screen.getByTestId('session-prompt-cache-state')).toHaveTextContent('Warm');
    expect(screen.getByTestId('session-prompt-cache-countdown')).toHaveTextContent('Expires in 4:20');

    await vi.advanceTimersByTimeAsync(201_000);
    expect(screen.getByTestId('session-prompt-cache-state')).toHaveTextContent('Expiring soon');

    await vi.advanceTimersByTimeAsync(60_000);
    expect(screen.getByTestId('session-prompt-cache-state')).toHaveTextContent('Cold');
    // 625,520 is above the 209,808 turn-start target.
    expect(screen.getByTestId('session-prompt-cache-consequence')).toHaveTextContent(
      'Next turn starts with projection to 25%',
    );
  });

  it('says no projection is needed when a cold prompt is already below the target', () => {
    render(PromptCacheStatus, {
      usage: opusUsage({
        prompt_tokens: 150_000,
        prompt_cache: { mode: 'explicit', state: 'cold', keepalive_active: false, evaluated_at: 5_000, ttl_seconds: 3_600, confirmed_at: 1_000, cold_after: 4_660, expiring_soon_after: 3_940 },
      }),
    });

    expect(screen.getByTestId('session-prompt-cache-consequence')).toHaveTextContent('No projection needed');
  });

  it('names provider-managed caches without a TTL', () => {
    render(PromptCacheStatus, { usage: opusUsage({ prompt_cache: { mode: 'provider_managed', keepalive_active: true } }) });

    expect(screen.getByTestId('session-prompt-cache-state')).toHaveTextContent('Provider-managed cache');
    expect(screen.getByText('active in this turn')).toBeTruthy();
  });
});
