import { cleanup, fireEvent, render, screen, waitFor } from '@testing-library/svelte';
import { afterEach, describe, expect, it, vi } from 'vitest';

import McpOAuthPanel from './McpOAuthPanel.svelte';

const mocks = vi.hoisted(() => ({
  status: vi.fn(),
  start: vi.fn(),
  complete: vi.fn(),
  disconnect: vi.fn(),
  listener: null as ((event: Record<string, unknown>) => void) | null,
}));

vi.mock('$lib/api/client', () => ({
  api: {
    tools: {
      mcpOAuthStatus: mocks.status,
      startMcpOAuth: mocks.start,
      completeMcpOAuth: mocks.complete,
      disconnectMcpOAuth: mocks.disconnect,
    },
  },
  asApiError: (error: unknown) => ({ message: error instanceof Error ? error.message : 'Request failed' }),
}));

vi.mock('$lib/ws/client', () => ({
  wsClient: {
    subscribe: vi.fn((listener: (event: Record<string, unknown>) => void) => {
      mocks.listener = listener;
      return vi.fn();
    }),
    acquireExecutorMonitor: vi.fn(() => vi.fn()),
  },
}));

vi.mock('$lib/stores/toasts', () => ({ addToast: vi.fn() }));

const pendingLoopback = {
  connected: false,
  pending_authorization: {
    flow: 'authorization_code',
    transaction_id: 'tx-1',
    expires_at: '2099-01-01T00:00:00Z',
    authorization_url: 'https://issuer.example/authorize?state=s',
    callback_mode: 'loopback_manual',
    redirect_uri: 'http://127.0.0.1:8976/oauth/callback',
  },
};

describe('McpOAuthPanel', () => {
  afterEach(() => {
    cleanup();
    vi.clearAllMocks();
  });

  it('loads status without a manual check', async () => {
    mocks.status.mockResolvedValueOnce({ connected: true, authorized: true, runtime_connected: true });
    render(McpOAuthPanel, { serverId: 'mcp-1' });

    expect(await screen.findByText('Connected', { exact: false })).toBeInTheDocument();
    expect(mocks.status).toHaveBeenCalledWith('mcp-1');
    expect(screen.queryByRole('button', { name: 'Check' })).not.toBeInTheDocument();
    expect(screen.getByRole('button', { name: 'Disconnect' })).toBeInTheDocument();
  });

  it('shows the authorization link and finishes from a pasted localhost address', async () => {
    mocks.status.mockResolvedValueOnce(pendingLoopback);
    mocks.complete.mockResolvedValueOnce({ connected: true, authorized: true, runtime_connected: false });
    render(McpOAuthPanel, { serverId: 'mcp-1' });

    const link = await screen.findByRole('link', { name: 'Open authorization' });
    expect(link).toHaveAttribute('href', 'https://issuer.example/authorize?state=s');
    expect(link).toHaveAttribute('target', '_blank');

    const callback = 'http://127.0.0.1:8976/oauth/callback?code=c&state=s';
    await fireEvent.input(screen.getByRole('textbox'), { target: { value: callback } });
    await fireEvent.click(screen.getByRole('button', { name: 'Complete' }));

    await waitFor(() => expect(mocks.complete).toHaveBeenCalledWith('mcp-1', callback));
    expect(await screen.findByText(/Connecting$/)).toBeInTheDocument();
    expect(screen.queryByRole('link', { name: 'Open authorization' })).not.toBeInTheDocument();
  });

  it('replaces a failure with the pushed connected status', async () => {
    mocks.status.mockResolvedValueOnce({ connected: false, authorized: false, invalid: true, status: 'invalid' });
    render(McpOAuthPanel, { serverId: 'mcp-1' });
    expect(await screen.findByText('Needs authorization', { exact: false })).toBeInTheDocument();

    mocks.listener?.({
      type: 'mcp_oauth_status_changed',
      server_id: 'mcp-1',
      status: { connected: true, authorized: true, runtime_connected: true },
    });

    expect(await screen.findByText('Connected', { exact: false })).toBeInTheDocument();
    expect(screen.queryByText('Needs authorization', { exact: false })).not.toBeInTheDocument();
  });

  it('ignores status pushes for other servers', async () => {
    mocks.status.mockResolvedValueOnce({ connected: false });
    render(McpOAuthPanel, { serverId: 'mcp-1' });
    expect(await screen.findByText('Not authorized', { exact: false })).toBeInTheDocument();

    mocks.listener?.({
      type: 'mcp_oauth_status_changed',
      server_id: 'mcp-2',
      status: { connected: true, authorized: true, runtime_connected: true },
    });

    expect(screen.getByText('Not authorized', { exact: false })).toBeInTheDocument();
    expect(screen.getByRole('button', { name: 'Authorize' })).toBeInTheDocument();
  });
});
