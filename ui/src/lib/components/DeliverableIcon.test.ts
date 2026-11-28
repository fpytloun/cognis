import { fireEvent, render, screen } from '@testing-library/svelte';
import { describe, expect, it } from 'vitest';
import DeliverableIcon from './DeliverableIcon.svelte';

describe('DeliverableIcon', () => {
  it('shows a named icon with its accessible name', () => {
    render(DeliverableIcon, { icon: { kind: 'name', name: 'activity', alt: 'Ops board' } });
    const icon = screen.getByTestId('deliverable-icon');
    expect(icon).toHaveAttribute('data-icon-state', 'named');
    expect(screen.getByRole('img', { name: 'Ops board' })).toBe(icon);
  });

  it('loads an authorized image only as <img>, naming it once loaded', async () => {
    render(DeliverableIcon, {
      icon: { kind: 'image', url: '/api/v1/deliverables/dlv_1/media/media_abc?w=160', alt: 'Coffee cup' },
      accessorConversationId: 'conv 1',
    });
    const icon = screen.getByTestId('deliverable-icon');
    const image = screen.getByTestId('deliverable-icon-image') as HTMLImageElement;
    expect(image.getAttribute('src')).toBe('/api/v1/deliverables/dlv_1/media/media_abc?w=160&accessor_conversation_id=conv%201');
    expect(icon).toHaveAttribute('data-icon-state', 'loading');
    await fireEvent.load(image);
    expect(icon).toHaveAttribute('data-icon-state', 'image');
    expect(screen.getByRole('img', { name: 'Coffee cup' })).toBe(icon);
    expect(icon.querySelector('svg')).toBeNull();
  });

  it('falls back when the image fails, and ignores off-origin or unknown icons', async () => {
    const { component, rerender } = render(DeliverableIcon, {
      icon: { kind: 'image', url: '/api/v1/deliverables/dlv_1/media/media_abc?w=160', alt: 'Cup' },
    });
    void component;
    await fireEvent.error(screen.getByTestId('deliverable-icon-image'));
    expect(screen.getByTestId('deliverable-icon')).toHaveAttribute('data-icon-state', 'fallback');
    expect(screen.queryByTestId('deliverable-icon-image')).toBeNull();

    await rerender({ icon: { kind: 'image', url: 'https://evil.test/x.svg', alt: 'Cup' } });
    expect(screen.queryByTestId('deliverable-icon-image')).toBeNull();
    // A surface-resolved source must also stay on the app or API origin.
    await rerender({ icon: { kind: 'image', alt: 'Cup' }, src: 'https://evil.test/pixel.png' });
    expect(screen.queryByTestId('deliverable-icon-image')).toBeNull();
    await rerender({ src: '/api/v1/deliverables/dlv_1/media/media_def' });
    expect(screen.getByTestId('deliverable-icon-image').getAttribute('src')).toBe('/api/v1/deliverables/dlv_1/media/media_def?w=160');
    await rerender({ src: '', icon: { kind: 'name', name: 'skull', alt: 'Cup' } });
    expect(screen.getByTestId('deliverable-icon')).toHaveAttribute('data-icon-state', 'fallback');
  });
});
