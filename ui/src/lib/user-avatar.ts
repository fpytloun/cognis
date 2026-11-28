import { apiUrl } from '$lib/config';

/** Avatar of a Cognis user known only by email; answers 404 when they have none. */
export function userAvatarUrl(email: string): string {
  return apiUrl(`/api/v1/users/${encodeURIComponent(email)}/avatar`);
}
