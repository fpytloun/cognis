import { cleanup, fireEvent, render, screen } from '@testing-library/svelte';
import { afterEach, describe, expect, it, vi } from 'vitest';
import DeleteUserDataDialog from './DeleteUserDataDialog.svelte';

const mocks = vi.hoisted(() => ({ deleteData: vi.fn() }));
vi.mock('$lib/api/client', async (importOriginal) => ({
  ...await importOriginal<typeof import('$lib/api/client')>(),
  api: { users: { deleteData: mocks.deleteData } },
}));

const EMAIL = 'gone@example.com';

function open() {
  const onDeleted = vi.fn();
  render(DeleteUserDataDialog, { email: EMAIL, onClose: vi.fn(), onDeleted });
  const button = screen.getByRole('button', { name: 'Delete user data' }) as HTMLButtonElement;
  const input = screen.getByLabelText(/to confirm/);
  return { button, input, onDeleted };
}

describe('DeleteUserDataDialog', () => {
  afterEach(() => { cleanup(); mocks.deleteData.mockReset(); });

  it('enables deletion only when the exact email is typed', async () => {
    const { button, input } = open();
    expect(button.disabled).toBe(true);
    await fireEvent.input(input, { target: { value: 'GONE@example.com' } });
    expect(button.disabled).toBe(true);
    await fireEvent.input(input, { target: { value: EMAIL } });
    expect(button.disabled).toBe(false);
  });

  it('lists what still depends on the data when deletion is refused', async () => {
    const { ApiError } = await import('$lib/api/client');
    mocks.deleteData.mockRejectedValue(new ApiError('Shared', {
      status: 409, code: 'user_data_shared', details: { blocking: { agent_grants: 2, owned_projects: 1 } },
    }));
    const { button, input, onDeleted } = open();
    await fireEvent.input(input, { target: { value: EMAIL } });
    await fireEvent.click(button);
    expect(await screen.findByRole('heading', { name: 'Data is still shared' })).toBeTruthy();
    expect(screen.getByRole('row', { name: 'Agent shares 2' })).toBeTruthy();
    expect(screen.getByRole('row', { name: 'Projects they own 1' })).toBeTruthy();
    expect(onDeleted).not.toHaveBeenCalled();
  });

  it('shows deleted counts after success', async () => {
    mocks.deleteData.mockResolvedValue({ email: EMAIL, deleted: { conversations: 4, agents: 1 } });
    const { button, input, onDeleted } = open();
    await fireEvent.input(input, { target: { value: EMAIL } });
    await fireEvent.click(button);
    expect(await screen.findByRole('heading', { name: 'User data deleted' })).toBeTruthy();
    expect(mocks.deleteData).toHaveBeenCalledWith(EMAIL);
    expect(screen.getByRole('row', { name: 'Conversations 4' })).toBeTruthy();
    expect(onDeleted).toHaveBeenCalledOnce();
  });
});
