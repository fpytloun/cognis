import { describe, expect, it } from 'vitest';
import {
  contextWindowAxis,
  contextWindowPreviewRequest,
  contextWindowTicks,
  effectiveLimit,
  formatKiloInput,
  formatTargetTokens,
  hasNoEffect,
  keyboardValue,
  missingLimits,
  optionForLimit,
  parseKiloInput,
  positionForValue,
  sliderValueAt,
  snapToAnchor,
  storedLimit,
  valueForPosition
} from '$lib/context-window-limit';
import type { ContextWindowOption, ContextWindowPreview } from '$lib/types/api';

const ANCHORS = [128_000, 200_000, 300_000, 400_000, 500_000, 600_000, 800_000, 1_000_000];

function option(limit: number | null, window: number, hard: number): ContextWindowOption {
  return {
    context_window_limit: limit,
    effective_context_window: window,
    available_prompt_tokens: hard,
    trigger_tokens: hard,
    cross_turn_target_tokens: hard,
    within_turn_target_tokens: hard
  };
}

function preview(window: number, input: number | null, noEffectFrom: number | null, extra: number[] = []): ContextWindowPreview {
  const grid: number[] = [];
  for (let limit = 64_000; limit < window; limit += 8_000) grid.push(limit);
  const limits = [...new Set([...grid, ...ANCHORS, ...extra])].filter((limit) => limit < window).sort((a, b) => a - b);
  return {
    provider_id: null,
    model: 'model',
    catalog_context_window: window,
    catalog_max_input_tokens: input,
    minimum_context_window_limit: 32_768,
    slider_min_tokens: 64_000,
    slider_step_tokens: 8_000,
    anchors: ANCHORS.filter((anchor) => anchor < window),
    no_effect_from_limit: noEffectFrom,
    options: [...limits.map((limit) => option(limit, limit, Math.round(limit * 0.8))), option(null, window, 660_000)]
  };
}

const OPUS = preview(1_000_000, 872_000, 904_768);
const LUNA = preview(400_000, 272_000, 304_768);

describe('log axis', () => {
  const axis = contextWindowAxis(OPUS)!;

  it('maps the edges and the geometric midpoint', () => {
    expect(axis).toEqual({ min: 64_000, max: 1_000_000, step: 8_000 });
    expect(positionForValue(axis, 64_000)).toBe(0);
    expect(positionForValue(axis, 1_000_000)).toBe(1);
    // sqrt(64k * 1M) = 252,982 sits at the middle of a log axis.
    expect(positionForValue(axis, Math.sqrt(64_000 * 1_000_000))).toBeCloseTo(0.5, 10);
    expect(positionForValue(axis, 10_000)).toBe(0);
    expect(positionForValue(axis, 2_000_000)).toBe(1);
  });

  it('gives 128k-300k about a third of a 1M track', () => {
    const span = positionForValue(axis, 300_000) - positionForValue(axis, 128_000);
    // ln(300/128) / ln(1000/64) = 0.3103
    expect(span).toBeCloseTo(0.3103, 3);
  });

  it('rounds positions to the 8k step and keeps the exact model maximum at the end', () => {
    expect(valueForPosition(axis, 0)).toBe(64_000);
    expect(valueForPosition(axis, 1)).toBe(1_000_000);
    expect(valueForPosition(axis, 0.5)).toBe(256_000);
    for (const position of [0.1, 0.33, 0.77, 0.99]) {
      expect(valueForPosition(axis, position) % 8_000).toBe(0);
    }
    expect(valueForPosition(axis, positionForValue(axis, 272_000))).toBe(272_000);
  });

  it('has no axis when the model window is not above the slider minimum', () => {
    expect(contextWindowAxis(preview(64_000, null, null))).toBeNull();
  });
});

describe('anchor snapping', () => {
  const axis = contextWindowAxis(OPUS)!;

  it('snaps values within the tolerance to anchors and the model maximum', () => {
    expect(snapToAnchor(axis, 296_000, ANCHORS)).toBe(300_000);
    expect(snapToAnchor(axis, 304_000, ANCHORS)).toBe(300_000);
    expect(snapToAnchor(axis, 992_000, ANCHORS)).toBe(1_000_000);
  });

  it('leaves values between anchors alone', () => {
    expect(snapToAnchor(axis, 272_000, ANCHORS)).toBe(272_000);
    expect(snapToAnchor(axis, 248_000, ANCHORS)).toBe(248_000);
  });

  it('lands on the anchor when dragging near its tick', () => {
    expect(sliderValueAt(axis, positionForValue(axis, 200_000) + 0.01, ANCHORS)).toBe(200_000);
  });

  it('steps by 8k with arrows and jumps between anchors with page keys', () => {
    expect(keyboardValue(axis, 272_000, 'ArrowRight', ANCHORS)).toBe(280_000);
    expect(keyboardValue(axis, 272_000, 'ArrowLeft', ANCHORS)).toBe(264_000);
    expect(keyboardValue(axis, 300_500, 'ArrowLeft', ANCHORS)).toBe(296_000);
    expect(keyboardValue(axis, 272_000, 'PageUp', ANCHORS)).toBe(300_000);
    expect(keyboardValue(axis, 272_000, 'PageDown', ANCHORS)).toBe(200_000);
    expect(keyboardValue(axis, 800_000, 'PageUp', ANCHORS)).toBe(1_000_000);
    expect(keyboardValue(axis, 64_000, 'ArrowLeft', ANCHORS)).toBe(64_000);
    expect(keyboardValue(axis, 272_000, 'Tab', ANCHORS)).toBeNull();
  });
});

describe('ticks', () => {
  it('shows only anchors below the model maximum, at their exact positions', () => {
    const axis = contextWindowAxis(LUNA)!;
    const { ticks } = contextWindowTicks(axis, LUNA.anchors, 1_000);
    expect(ticks.map((tick) => tick.label)).toEqual(['64k', '128k', '200k', '300k', 'Model max (400k)']);
    expect(ticks[2].position).toBeCloseTo(Math.log(200 / 64) / Math.log(400 / 64), 10);
    expect(ticks.at(-1)).toMatchObject({ value: 400_000, position: 1, align: 'end' });
  });

  it('keeps every label on a wide track and drops colliding labels on a narrow one', () => {
    const axis = contextWindowAxis(OPUS)!;
    const wide = contextWindowTicks(axis, OPUS.anchors, 1_600);
    expect(wide.labelled.size).toBe(9);

    const narrow = contextWindowTicks(axis, OPUS.anchors, 300);
    expect(narrow.labelled.has(1_000_000)).toBe(true);
    expect(narrow.labelled.has(64_000)).toBe(true);
    expect(narrow.labelled.has(800_000)).toBe(false);
    expect(narrow.ticks).toHaveLength(9);
  });
});

describe('stored values', () => {
  it('round-trips off-anchor values unchanged', () => {
    const agent = { kind: 'agent' } as const;
    for (const stored of [272_000, 300_500, 400_000]) {
      const limit = effectiveLimit(stored, agent, OPUS.catalog_context_window);
      expect(limit).toBe(stored);
      expect(storedLimit(limit, agent, OPUS.catalog_context_window)).toBe(stored);
      expect(parseKiloInput(formatKiloInput(stored))).toBe(stored);
    }
    expect(formatKiloInput(272_000)).toBe('272');
    expect(formatKiloInput(300_500)).toBe('300.5');
  });

  it('maps the model maximum to null for agents and to the catalog window for profiles', () => {
    expect(effectiveLimit(null, { kind: 'agent' }, 400_000)).toBe(400_000);
    expect(storedLimit(400_000, { kind: 'agent' }, 400_000)).toBeNull();
    expect(storedLimit(400_000, { kind: 'profile', inheritedValue: 272_000 }, 400_000)).toBe(400_000);
    // A stored limit above this model's window means its maximum.
    expect(effectiveLimit(600_000, { kind: 'agent' }, 400_000)).toBe(400_000);
  });

  it('shows the inherited agent value for a profile without its own', () => {
    expect(effectiveLimit(null, { kind: 'profile', inheritedValue: 272_000 }, 1_000_000)).toBe(272_000);
    expect(effectiveLimit(null, { kind: 'profile', inheritedValue: null }, 1_000_000)).toBe(1_000_000);
  });

  it('requests budgets only for stored values the preview lacks', () => {
    expect(missingLimits(null, [300_500, null, undefined])).toEqual([300_500]);
    expect(missingLimits(OPUS, [272_000, 300_500, 2_000_000, null])).toEqual([300_500]);
    const withStored = preview(1_000_000, 872_000, 904_768, [300_500]);
    expect(missingLimits(withStored, [300_500])).toEqual([]);
    expect(optionForLimit(withStored, 300_500)?.effective_context_window).toBe(300_500);
    expect(optionForLimit(OPUS, 1_000_000)?.context_window_limit).toBeNull();
  });

  it('rejects unusable numeric input', () => {
    expect(parseKiloInput('')).toBeNull();
    expect(parseKiloInput('abc')).toBeNull();
    expect(parseKiloInput('-5')).toBeNull();
    expect(parseKiloInput(' 128 ')).toBe(128_000);
  });
});

describe('no-effect range', () => {
  it('flags limits from the reported boundary up to the model maximum', () => {
    expect(hasNoEffect(LUNA, 304_767)).toBe(false);
    expect(hasNoEffect(LUNA, 304_768)).toBe(true);
    expect(hasNoEffect(LUNA, 392_000)).toBe(true);
    // The model maximum itself is the reference, not a no-effect choice.
    expect(hasNoEffect(LUNA, 400_000)).toBe(false);
    expect(hasNoEffect(preview(200_000, null, null), 192_000)).toBe(false);
  });
});

describe('preview request and formatting', () => {
  it('builds preview requests for Cognis routes', () => {
    expect(
      contextWindowPreviewRequest({ providerId: 'cognis', model: 'cognis/dev', maxTokens: 0, includeLimits: [300_500] })
    ).toEqual({ provider_id: null, model: 'cognis/dev', max_tokens: null, include_limits: [300_500] });
  });

  it('rounds derived targets to whole thousands', () => {
    expect(formatTargetTokens(225_069)).toBe('225k');
    expect(formatTargetTokens(304_768)).toBe('305k');
  });
});
