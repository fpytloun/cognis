import { cleanup, fireEvent, render, screen } from '@testing-library/svelte';
import { afterEach, expect, it, vi } from 'vitest';
import ActionFilePicker from './ActionFilePicker.svelte';

afterEach(() => {
  cleanup();
  vi.restoreAllMocks();
});

it('reports an image preview read failure', async () => {
  vi.spyOn(FileReader.prototype, 'readAsDataURL').mockImplementation(function (this: FileReader) {
    queueMicrotask(() => this.dispatchEvent(new Event('error')));
  });
  const { container } = render(ActionFilePicker, {
    props: {
      label: 'Photo',
      input: { type: 'file', accept: ['image/*'], max_bytes: 1024, max_files: 1 },
      onchange: () => {},
    },
  });
  const input = container.querySelector('input[type="file"]') as HTMLInputElement;
  await fireEvent.change(input, {
    target: { files: [new File(['photo'], 'label.png', { type: 'image/png' })] },
  });
  expect(await screen.findByRole('alert')).toHaveTextContent('Could not load the image preview.');
  expect(screen.getByText('label.png')).toBeInTheDocument();
});
