import { describe, expect, it } from 'vitest';
import { routeTargetAccess } from './inference-routes';

describe('routeTargetAccess', () => {
  const providers = [
    { provider_id: 'shared', owner_email: 'system@cognis.local' },
    { provider_id: 'mine', owner_email: 'admin@example.com' }
  ];

  it('marks system providers as shared and personal providers as private', () => {
    expect(routeTargetAccess('shared', providers)).toBe('shared');
    expect(routeTargetAccess('mine', providers)).toBe('private');
  });

  it("marks providers the viewer cannot see as another user's", () => {
    expect(routeTargetAccess('someone-else', providers)).toBe('other');
  });
});
