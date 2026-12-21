import { createCachedGet } from './cachedGet';

/**
 * Shared, short-lived cache for `GET /api/admin/me/permissions`.
 *
 * Previously every permission hook instance (the nav, HomeGrid, each pharmacy
 * tab, and ~8 places inside the physiotherapy module) fired its own request
 * on mount. Concurrent callers now share one request and the answer is reused
 * for 60s. Invalidate after editing role permissions.
 */
const myPermissions = createCachedGet('/api/admin/me/permissions', { ttlMs: 60 * 1000 });

export const getMyPermissions = myPermissions.get;
export const invalidateMyPermissions = myPermissions.invalidate;
