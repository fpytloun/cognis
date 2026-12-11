import { describe, expect, it } from 'vitest';
import {
  CUSTOM_CHANNEL, MAX_MESSAGE_CHARS, actionInputsError, allowedLink, frameActionMetadata, paramValueError, parseFrameMessage,
} from './protocol';
import type { ActionDefinition } from '$lib/components/rich/actions';

const instance = 'frame-1';
const message = (body: Record<string, unknown>) => ({ channel: CUSTOM_CHANNEL, instance, ...body });

describe('custom frame protocol', () => {
  it('accepts exactly the declared message shapes', () => {
    expect(parseFrameMessage({ channel: CUSTOM_CHANNEL, type: 'ready' }, null)).toEqual({ type: 'ready' });
    expect(parseFrameMessage(message({ type: 'resize', height: 420 }), instance)).toEqual({ type: 'resize', height: 420 });
    expect(parseFrameMessage(message({ type: 'set_params', request: 1, params: { process: 'Washed' } }), instance))
      .toEqual({ type: 'set_params', request: 1, params: { process: 'Washed' } });
    expect(parseFrameMessage(message({ type: 'run_action', request: 2, name: 'log', inputs: { grams: 18 }, activated: false }), instance))
      .toEqual({ type: 'run_action', request: 2, name: 'log', inputs: { grams: 18 }, activated: false });
    expect(parseFrameMessage(message({ type: 'navigated' }), instance)).toEqual({ type: 'navigated' });
    expect(parseFrameMessage(message({ type: 'open_link', request: 3, url: 'https://kofio.cz/kava', activated: true }), instance))
      .toEqual({ type: 'open_link', request: 3, url: 'https://kofio.cz/kava', activated: true });
  });

  it('opens only http(s) links to a declared host or its subdomains', () => {
    const hosts = ['kofio.cz', 'youtube.com'];
    expect(allowedLink('https://kofio.cz/kava?den=3#hodnoceni', hosts)).toBe('https://kofio.cz/kava?den=3#hodnoceni');
    expect(allowedLink('https://www.youtube.com/watch?v=dQw4w9WgXcQ', hosts)).toBe('https://www.youtube.com/watch?v=dQw4w9WgXcQ');
    expect(allowedLink('HTTP://KOFIO.CZ', hosts)).toBe('http://kofio.cz/');
    for (const url of [
      'https://evilkofio.cz/', 'https://kofio.cz.evil.example/', 'https://user@kofio.cz/',
      'https://evil.example\\@kofio.cz/', 'javascript:alert(1)//kofio.cz', 'data:text/html,kofio.cz',
      '//kofio.cz/', 'https://youtu.be/dQw4w9WgXcQ', `https://kofio.cz/${'x'.repeat(2100)}`,
    ]) expect(allowedLink(url, hosts)).toBeNull();
    expect(allowedLink('https://kofio.cz/', [])).toBeNull();
  });

  it.each([
    ['another channel', { channel: 'cognis-find', instance, type: 'resize', height: 1 }],
    ['an unknown type', message({ type: 'navigate', url: 'https://example.com' })],
    ['an extra key', message({ type: 'resize', height: 1, token: 'x' })],
    ['a missing key', message({ type: 'set_params', params: {} })],
    ['another instance', { channel: CUSTOM_CHANNEL, instance: 'other', type: 'resize', height: 1 }],
    ['a non-finite number', message({ type: 'resize', height: Number.POSITIVE_INFINITY })],
    ['a non-JSON value', message({ type: 'set_params', request: 1, params: { when: new Date() } })],
    ['a cloned Map', message({ type: 'set_params', request: 1, params: { values: new Map() } })],
    ['an invalid request id', message({ type: 'set_params', request: 0, params: {} })],
    ['a fractional request id', message({ type: 'set_params', request: 1.5, params: {} })],
    ['an invalid action name', message({ type: 'run_action', request: 1, name: '../log', inputs: {}, activated: true })],
    ['a run without the shell activation stamp', message({ type: 'run_action', request: 1, name: 'log', inputs: {} })],
    ['a link that is not a string', message({ type: 'open_link', request: 1, url: { href: 'https://kofio.cz' }, activated: true })],
    ['an oversized link', message({ type: 'open_link', request: 1, url: 'https://kofio.cz/' + 'x'.repeat(2048), activated: true })],
    ['a link without the shell activation stamp', message({ type: 'open_link', request: 1, url: 'https://kofio.cz/' })],
    ['an invalid input name', message({ type: 'run_action', request: 1, name: 'log', inputs: { 'a b': 1 }, activated: true })],
    ['an array of params', message({ type: 'set_params', request: 1, params: ['process'] })],
    ['an oversized message', message({ type: 'set_params', request: 1, params: { notes: 'x'.repeat(MAX_MESSAGE_CHARS) } })],
    ['a sparse array with a huge length', message({ type: 'set_params', request: 1, params: { origin: new Array(1e9) } })],
    ['an array whose hole hides a side property', message({ type: 'set_params', request: 1, params: {
      origin: Object.assign([, 'Kenya'], { extra: 'x'.repeat(MAX_MESSAGE_CHARS) }),
    } })],
    ['a deep value', message({ type: 'set_params', request: 1, params: { deep: JSON.parse('['.repeat(40) + ']'.repeat(40)) } })],
    ['a second ready', { channel: CUSTOM_CHANNEL, type: 'ready' }],
    ['a string', 'resize'],
  ])('rejects %s', (_label, data) => {
    expect(parseFrameMessage(data, instance)).toBeNull();
  });

  it('checks param values against their declared type and current options', () => {
    const process = { type: 'enum' as const, options: ['All', 'Washed'], default: 'All' };
    expect(paramValueError('process', process, 'Washed', ['All', 'Washed'])).toBeNull();
    expect(paramValueError('process', process, 'Honey', ['All', 'Washed'])).not.toBeNull();
    expect(paramValueError('process', process, ['Washed'], ['All', 'Washed'])).not.toBeNull();
    const origins = { type: 'enum' as const, multiple: true, options: { bind: '{{ x }}' } };
    expect(paramValueError('origin', origins, ['Kenya'], ['Kenya', 'Brazil'])).toBeNull();
    expect(paramValueError('origin', origins, ['Mars'], ['Kenya'])).not.toBeNull();
    const dose = { type: 'number' as const, min: 10, max: 30, default: 18 };
    expect(paramValueError('dose', dose, 18, null)).toBeNull();
    expect(paramValueError('dose', dose, 31, null)).not.toBeNull();
    expect(paramValueError('dose', dose, '18', null)).not.toBeNull();
    expect(paramValueError('period', { type: 'date_range', default: 'last_90_days', max_span_days: 400 }, 'last_30_days', null)).toBeNull();
    expect(paramValueError('period', { type: 'date_range', default: 'last_90_days', max_span_days: 400 }, 'forever', null)).not.toBeNull();
    // Evaluation rejects a reversed range or one longer than the span; so does the bridge.
    const week = { type: 'date_range' as const, default: 'last_7_days', max_span_days: 7 };
    expect(paramValueError('period', week, ['2026-11-01T00:00:00Z', '2026-11-08T00:00:00Z'], null)).toBeNull();
    expect(paramValueError('period', week, ['2026-11-08T00:00:00Z', '2026-11-01T00:00:00Z'], null)).not.toBeNull();
    expect(paramValueError('period', week, ['2026-11-01T00:00:00Z', '2026-11-01T00:00:00Z'], null)).not.toBeNull();
    expect(paramValueError('period', week, ['2026-11-01T00:00:00Z', '2026-11-09T00:00:00Z'], null)).not.toBeNull();
    // A preset longer than the span, and an instant without an offset, would fail evaluation too.
    expect(paramValueError('period', week, 'this_week', null)).toBeNull();
    expect(paramValueError('period', week, 'last_30_days', null)).not.toBeNull();
    expect(paramValueError('period', week, ['2026-11-01T00:00:00', '2026-11-02T00:00:00'], null)).not.toBeNull();
    // Browsers roll 30 February over to March; Python rejects it, so the bridge does too.
    expect(paramValueError('period', week, ['2026-02-27T00:00:00Z', '2026-02-30T00:00:00Z'], null)).not.toBeNull();
    expect(paramValueError('period', week, ['2026-02-27T00:00:00Z', '2026-02-28T24:00:00Z'], null)).not.toBeNull();
    expect(paramValueError('period', week, ['2028-02-27T00:00:00+01:00', '2028-02-29T10:30:00.5+01:00'], null)).toBeNull();
    // Days are counted in the document's zone: 2 Nov 01:00 to 9 Nov 23:00 in Auckland is seven
    // days, eight in UTC.
    const auckland = ['2026-11-01T12:00:00Z', '2026-11-09T10:00:00Z'];
    expect(paramValueError('period', week, auckland, null, 'Pacific/Auckland')).toBeNull();
    expect(paramValueError('period', week, auckland, null, 'UTC')).not.toBeNull();
    // Both 02:30 on 25 Oct 2026 in Prague: an hour apart, but equal wall times for evaluation.
    const repeated = ['2026-10-25T00:30:00Z', '2026-10-25T01:30:00Z'];
    expect(paramValueError('period', week, repeated, null, 'Europe/Prague')).not.toBeNull();
    expect(paramValueError('period', week, repeated, null, 'UTC')).toBeNull();
    expect(paramValueError('missing', undefined, 1, null)).not.toBeNull();
  });

  it('checks frame-supplied action inputs before admission', () => {
    const log: ActionDefinition = {
      label: 'Log a brew',
      inputs: {
        grams: { type: 'number', min: 1, max: 60, default: 18, integer: true },
        note: { type: 'text', max_length: 20 },
        rating: { type: 'enum', options: ['good', 'bad'] },
      },
    };
    expect(actionInputsError('log', log, { grams: 18, note: 'ok', rating: 'good' })).toBeNull();
    expect(actionInputsError('log', log, { grams: 18.5 })).not.toBeNull();
    expect(actionInputsError('log', log, { grams: 600 })).not.toBeNull();
    expect(actionInputsError('log', log, { note: 'x'.repeat(21) })).not.toBeNull();
    expect(actionInputsError('log', log, { rating: 'great' })).not.toBeNull();
    expect(actionInputsError('log', log, { label: 'art_1' })).not.toBeNull();
    expect(actionInputsError('drop', undefined, {})).not.toBeNull();
  });

  it('gives the frame labels and input shapes, never workflows, prompts or bound templates', () => {
    const definitions: Record<string, ActionDefinition & Record<string, unknown>> = {
      log: {
        label: 'Log a brew', confirm: true, workflow: { steps: [{ name: 'secret-step' }] },
        inputs: {
          grams: { type: 'number', min: 1, max: 60, default: { bind: '{{ data.state.dose }}' } },
          photo: { type: 'file', accept: ['image/*'], max_bytes: 10, max_files: 1 },
          origin: { type: 'enum', options: { bind: '{{ data.origins }}' } },
        },
      },
      ask: { label: 'Ask', chat: 'Private agent prompt' },
    };
    const metadata = frameActionMetadata(['log'], definitions, { log: { origin: ['Kenya'] } });
    expect(metadata).toEqual({
      log: {
        label: 'Log a brew', description: null, confirm: true, one_click: false,
        inputs: {
          grams: { type: 'number', min: 1, max: 60, label: null, description: null },
          origin: { type: 'enum', options: ['Kenya'], label: null, description: null },
        },
      },
    });
    expect(JSON.stringify(metadata)).not.toMatch(/secret-step|Private agent prompt|bind/);
  });
});
