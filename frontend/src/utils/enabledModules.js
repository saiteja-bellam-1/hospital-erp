import { createCachedGet } from './cachedGet';

/**
 * Shared, short-lived cache for `GET /api/system/enabled-modules`.
 *
 * The endpoint is hit by the dashboard shell and by a dozen module pages on
 * every mount. The answer only changes when an admin toggles a module or a
 * license is uploaded, so we cache it briefly and dedupe concurrent calls.
 *
 * `getEnabledModules()` resolves to an axios-shaped `{ data }` object so it is
 * a drop-in replacement for `axios.get('/api/system/enabled-modules')`.
 * Call `invalidateEnabledModules()` after anything that can change the answer.
 */
const enabledModules = createCachedGet('/api/system/enabled-modules', {
  ttlMs: 60 * 1000,
  normalize: (d) => (Array.isArray(d) ? d : []),
});

export const getEnabledModules = enabledModules.get;
export const invalidateEnabledModules = enabledModules.invalidate;
