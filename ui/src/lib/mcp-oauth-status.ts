import { statusPresentation, type StatusPresentation } from '$lib/status';

export type MCPOAuthStatus = {
  connected: boolean;
  authorized?: boolean;
  runtime_connected?: boolean;
  authorization_required?: boolean;
  invalid?: boolean;
  outcome_unknown?: boolean;
  issuer?: string | null;
  resource?: string | null;
  scopes?: string[];
  expires_at?: string | null;
  access_token_expires_at?: string | null;
  authorization_expires_at?: string | null;
  refreshable?: boolean;
  refresh_state?: string;
  refresh_failure_count?: number;
  next_refresh_attempt_at?: string | null;
  last_refresh_error_code?: string | null;
  last_refresh_error_description?: string | null;
  last_refresh_error_at?: string | null;
  status?: string;
  pending_authorization?: MCPOAuthPendingAuthorization | null;
};

export type MCPOAuthPendingAuthorization = {
  flow: 'authorization_code' | 'device_code';
  transaction_id: string;
  expires_at: string;
  authorization_url?: string | null;
  callback_mode?: string | null;
  oauth_executor_id?: string | null;
  oauth_executor_name?: string | null;
  redirect_uri?: string | null;
  verification_uri?: string | null;
  verification_uri_complete?: string | null;
  user_code?: string | null;
};

export type MCPOAuthPhase =
  | 'loading'
  | 'unavailable'
  | 'not_authorized'
  | 'awaiting_authorization'
  | 'connecting'
  | 'connected'
  | 'attention';

const PHASE_PRESENTATION: Record<MCPOAuthPhase, { label: string; status: string }> = {
  loading: { label: 'Checking', status: 'queued' },
  unavailable: { label: 'Status unavailable', status: 'unknown' },
  not_authorized: { label: 'Not authorized', status: 'warning' },
  awaiting_authorization: { label: 'Waiting for authorization', status: 'waiting' },
  connecting: { label: 'Connecting', status: 'running' },
  connected: { label: 'Connected', status: 'ready' },
  attention: { label: 'Needs authorization', status: 'failed' }
};

/** One lifecycle phase drives the badge, colour and offered actions. */
export function mcpOAuthPhase(status: MCPOAuthStatus | undefined): MCPOAuthPhase {
  if (!status) return 'loading';
  if (status.status === 'unavailable') return 'unavailable';
  // A started (re)authorization stays actionable even while an older token still works.
  if (status.pending_authorization) return 'awaiting_authorization';
  if (status.connected) return status.runtime_connected === false ? 'connecting' : 'connected';
  if (status.authorized && status.refresh_state === 'refresh_due') return 'connecting';
  // Never authorized (no token metadata) or deliberately disconnected.
  if ((status.authorized === undefined && !status.status) || status.status === 'revoked') {
    return 'not_authorized';
  }
  return 'attention';
}

export function mcpOAuthPhasePresentation(phase: MCPOAuthPhase): StatusPresentation {
  const { label, status } = PHASE_PRESENTATION[phase];
  return { ...statusPresentation(status), label };
}

function formatDateTime(value: string): string {
  return new Date(value).toLocaleString();
}

export function formatMcpOAuthStatus(status: MCPOAuthStatus | undefined): string {
  const phase = mcpOAuthPhase(status);
  if (!status || phase === 'loading') {
    return 'Checking authorization status…';
  }
  if (phase === 'unavailable') {
    return 'Authorization status could not be loaded.';
  }
  if (phase === 'not_authorized') {
    return 'Authorize this server to use its tools.';
  }
  if (phase === 'awaiting_authorization') {
    return 'Finish authorization in the browser.';
  }
  if (!status.connected) {
    if (status.outcome_unknown || status.refresh_state === 'outcome_unknown') {
      return 'MCP server is not functional: the refresh outcome is unknown and the refresh token may have rotated. Re-authenticate before retrying.';
    }
    if (status.invalid || status.refresh_state === 'invalid') {
      const reason = status.last_refresh_error_code ? ` (${status.last_refresh_error_code})` : '';
      return `MCP server is not functional: OAuth authorization is invalid${reason}. Re-authenticate to use this server.`;
    }
    if (status.refresh_state === 'retry_backoff') {
      const retryAt = status.next_refresh_attempt_at
        ? ` Retry is scheduled for ${formatDateTime(status.next_refresh_attempt_at)}.`
        : '';
      return `MCP server is not functional: token refresh failed temporarily${status.last_refresh_error_code ? ` (${status.last_refresh_error_code})` : ''}.${retryAt}`;
    }
    if (status.authorization_expires_at && new Date(status.authorization_expires_at).getTime() <= Date.now()) {
      return `MCP server is not functional: refresh authorization expired at ${formatDateTime(status.authorization_expires_at)}. Re-authenticate to use this server.`;
    }
    if (!status.refreshable && status.access_token_expires_at && new Date(status.access_token_expires_at).getTime() <= Date.now()) {
      return `MCP server is not functional: access token expired at ${formatDateTime(status.access_token_expires_at)} and no refresh token is available. Re-authenticate to use this server.`;
    }
    if (status.authorized && status.refresh_state === 'refresh_due') {
      return 'OAuth authorization is refreshable, but the access token is expired and runtime refresh is pending.';
    }
    return `MCP server is not functional: not connected${status.status ? ` (${status.status})` : ''}. Re-authenticate to use this server.`;
  }

  // The badge already says Connected; the detail line adds only new facts.
  const details: string[] = status.runtime_connected === false ? ['Authorized; executors are reconnecting'] : [];
  const accessTokenExpiresAt = status.access_token_expires_at;
  if (accessTokenExpiresAt) {
    details.push(`access token valid until ${formatDateTime(accessTokenExpiresAt)}`);
  }
  const authorizationExpiresAt = status.authorization_expires_at;
  if (authorizationExpiresAt) {
    details.push(`authorization refreshable until ${formatDateTime(authorizationExpiresAt)}`);
  } else if (status.refreshable) {
    details.push('authorization refreshable; no refresh expiry reported');
  } else if (accessTokenExpiresAt) {
    details.push('manual authorization required after access token expires');
  }

  if (details.length === 0) {
    return 'Tools are available.';
  }
  const text = details.join(' · ');
  return text.charAt(0).toUpperCase() + text.slice(1);
}
