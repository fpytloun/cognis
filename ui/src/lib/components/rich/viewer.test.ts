import { fireEvent, render, screen, waitFor } from '@testing-library/svelte';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import DocumentToolbar from '../document/DocumentToolbar.svelte';
import RichDeliverable from './RichDeliverable.svelte';
import ViewerIcon from './ViewerIcon.svelte';
import { heroBadges } from './hero-badges';
import { setViewerTheme } from './viewer-theme';

describe('viewer chrome', () => {
  it('uses the same square-and-up-arrow share glyph as native sharing controls', () => {
    const { container } = render(ViewerIcon, { name: 'share' });
    const icon = container.querySelector('[data-viewer-icon="share"]');
    expect(icon).toHaveClass('lucide-share');
    expect(icon).toHaveAttribute('aria-hidden', 'true');
    expect(icon).not.toHaveClass('lucide-link', 'lucide-external-link', 'lucide-share-2');
  });
  beforeEach(() => setViewerTheme('system'));
  afterEach(() => {
    document.documentElement.removeAttribute('data-resolved-theme');
    document.documentElement.removeAttribute('data-theme-family');
  });
  it('omits theme controls from in-app viewer chrome', () => {
    render(DocumentToolbar, {});
    expect(screen.queryByRole('button', { name: /^Theme:/ })).toBeNull();
    expect(screen.getByRole('toolbar', { name: 'Document toolbar' })).toBeTruthy();
  });
  it('keeps embedded and fullscreen documents on live app appearance despite saved reader overrides', async () => {
    setViewerTheme('light');
    document.documentElement.dataset.resolvedTheme = 'dark';
    document.documentElement.dataset.themeFamily = 'paper';
    render(RichDeliverable, {
      surface: 'embedded', title: 'App report',
      payload: { blocks: [{ type: 'markdown', content: 'Report body' }] },
    });
    const root = screen.getByTestId('rich-deliverable');
    await waitFor(() => expect(root).toHaveAttribute('data-viewer-theme', 'dark'));
    expect(root).toHaveAttribute('data-theme-family', 'paper');
    await fireEvent.click(screen.getByRole('button', { name: 'Open fullscreen' }));
    const full = document.querySelector('.rich-full');
    expect(full).toHaveAttribute('data-viewer-theme', 'dark');
    expect(screen.queryByRole('button', { name: /^Theme:/ })).toBeNull();
    document.documentElement.dataset.resolvedTheme = 'light';
    setViewerTheme('dark');
    await waitFor(() => expect(root).toHaveAttribute('data-viewer-theme', 'light'));
    expect(full).toHaveAttribute('data-viewer-theme', 'light');
    await fireEvent.click(await screen.findByRole('button', { name: 'Close' }));
  });
  it('keeps a long title whole and persists an explicit theme', async () => {
    const title = 'A long document title '.repeat(40);
    render(DocumentToolbar, { title, titleAlways: true, themeToggle: true });
    expect(await screen.findByTitle(title.trim())).toHaveTextContent(title.trim());
    await fireEvent.click(await screen.findByRole('button', { name: 'Theme: system. Switch to light theme' }));
    expect(localStorage.getItem('cognis-rich-viewer-theme')).toBe('light');
  });
  it('cycles the theme control through light, dark and system', async () => {
    const { container } = render(DocumentToolbar, { themeToggle: true });
    await screen.findByRole('button', { name: /^Theme:/ });
    const theme = container.querySelector('.theme-control') as HTMLButtonElement;
    expect(theme).toHaveAttribute('data-theme-mode', 'system');
    await fireEvent.click(theme);
    expect(theme).toHaveAttribute('data-theme-mode', 'light');
    expect(theme.querySelector('svg')).toHaveAttribute('data-viewer-icon', 'light');
    await fireEvent.click(theme);
    expect(theme).toHaveAttribute('data-theme-mode', 'dark');
    await fireEvent.click(theme);
    expect(theme).toHaveAttribute('data-theme-mode', 'system');
  });
  it('puts the contents toggle first and reports its state', async () => {
    const onToggleToc = vi.fn();
    const { container } = render(DocumentToolbar, { toc: true, tocOpen: true, onToggleToc, themeToggle: true });
    const toggle = await screen.findByRole('button', { name: 'Open table of contents' });
    const controls = Array.from(container.querySelectorAll('[role="toolbar"] button')).map(el => el.getAttribute('aria-label'));
    expect(controls[0]).toBe('Open table of contents');
    expect(toggle).toHaveAttribute('aria-expanded', 'true');
    await fireEvent.click(toggle);
    expect(onToggleToc).toHaveBeenCalledOnce();
  });
  it('renders no bar when it has nothing to hold', async () => {
    render(DocumentToolbar, { hasActions: false });
    expect(screen.queryByRole('toolbar', { name: 'Document toolbar' })).toBeNull();
  });
  it('opens the contents from the title, closes on Escape and jumps on choice', async () => {
    const block = { type: 'markdown' };
    const item = (anchor: string, label: string) => ({ anchor, requestedAnchor: anchor, label, level: 2 as const, block });
    const onNavigateContents = vi.fn();
    render(DocumentToolbar, { title: 'Report', titleAlways: true, contents: [item('a', 'Alpha'), item('b', 'Beta')], onNavigateContents });
    const title = await screen.findByRole('button', { name: 'Report' });
    await fireEvent.click(title);
    const list = await screen.findByRole('navigation', { name: 'Document contents' });
    expect(Array.from(list.querySelectorAll('button')).map(button => button.textContent?.trim())).toEqual(['Top', 'Alpha', 'Beta']);
    await fireEvent.keyDown(list, { key: 'Escape' });
    expect(screen.queryByRole('navigation', { name: 'Document contents' })).toBeNull();
    expect(title).toHaveFocus();
    await fireEvent.click(title);
    await fireEvent.click(await screen.findByRole('button', { name: 'Beta' }));
    expect(onNavigateContents).toHaveBeenCalledWith(expect.objectContaining({ anchor: 'b' }));
    expect(screen.queryByRole('navigation', { name: 'Document contents' })).toBeNull();
  });
  it('closes the contents list when focus leaves it, so Escape then belongs to the surrounding dialog', async () => {
    const block = { type: 'markdown' };
    render(DocumentToolbar, { title: 'Report', titleAlways: true, contents: [{ anchor: 'a', requestedAnchor: 'a', label: 'Alpha', level: 2 as const, block }] });
    await fireEvent.click(await screen.findByRole('button', { name: 'Report' }));
    const list = await screen.findByRole('navigation', { name: 'Document contents' });
    await fireEvent.focusOut(list, { relatedTarget: document.body });
    expect(screen.queryByRole('navigation', { name: 'Document contents' })).toBeNull();
  });
  it('normalizes typed badges without rendering unknown objects', () => {
    expect(heroBadges([{ label: 'Approved', tone: 'success' }, { label: 'Pending', tone: 'unknown' }, {}, 'Legacy']))
      .toEqual([{ label: 'Approved', tone: 'success' }, { label: 'Pending', tone: 'neutral' }, { label: 'Legacy', tone: 'neutral' }]);
  });
  it('reports clipboard rejection and renders summary KV', async () => {
    Object.defineProperty(navigator, 'clipboard', {
      configurable: true, value: { writeText: vi.fn().mockRejectedValue(new Error('denied')) },
    });
    const { container } = render(RichDeliverable, {
      surface: 'standalone',
      payload: { blocks: [
        { type: 'hero', title: 'Report', badges: [{ label: 'Approved', tone: 'success' }] },
        { type: 'kv', variant: 'summary', items: [{ label: 'Source', value: 'Verified' }] },
      ] },
    });
    expect(container.querySelector('.rich-kv-summary')).toHaveTextContent('Verified');
    expect(container.querySelector('.rich-hero-badges .tone-success')).toHaveTextContent('Approved');
    await fireEvent.click(await screen.findByRole('button', { name: 'Copy document' }));
    expect(await screen.findByRole('alert')).toHaveTextContent('Could not copy');
    expect(screen.queryByRole('button', { name: 'Copied' })).toBeNull();
  });
});
