import { afterEach, expect, it } from 'vitest';
import { writable } from 'svelte/store';
import { chatBlockPicker } from './chat-block-picker';

let root: HTMLElement;
afterEach(() => { root?.remove(); document.getSelection()?.removeAllRanges(); });

function mount(active: boolean) {
  root = document.createElement('div');
  root.innerHTML = '<p>Intro <a href="/x">link</a> text.</p><ul><li>Parent item<ul><li>Child item</li></ul></li></ul>';
  document.body.append(root);
  const mode = writable(active);
  const action = chatBlockPicker(root, { active: mode, enabled: true });
  return { mode, action };
}
function tap(element: Element) {
  element.dispatchEvent(new PointerEvent('pointerdown', { bubbles: true, button: 0, clientX: 5, clientY: 5, pointerType: 'mouse' }));
  element.dispatchEvent(new PointerEvent('pointerup', { bubbles: true, button: 0, clientX: 5, clientY: 5, pointerType: 'mouse' }));
}
const selected = () => document.getSelection()?.toString() ?? '';

it('in comment mode a click selects the text of the element under it', () => {
  mount(true);
  expect(root.classList.contains('chat-feedback-commenting')).toBe(true);
  tap(root.querySelector('p')!);
  expect(selected()).toBe('Intro link text.');
});

it('a list item with a nested list selects only its own line', () => {
  mount(true);
  tap(root.querySelector('li')!.firstChild!.parentElement!);
  expect(selected().trim()).toBe('Parent item');
  tap(root.querySelector('li li')!);
  expect(selected()).toBe('Child item');
});

it('does nothing outside comment mode or on links, and follows the mode', () => {
  const { mode } = mount(false);
  tap(root.querySelector('p')!);
  expect(selected()).toBe('');
  mode.set(true);
  tap(root.querySelector('a')!);
  expect(selected()).toBe('');
  mode.set(false);
  expect(root.classList.contains('chat-feedback-commenting')).toBe(false);
});
