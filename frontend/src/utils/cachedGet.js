import axios from 'axios';

/**
 * Build a tiny shared cache around a GET endpoint whose answer rarely
 * changes but is requested by many components on every navigation
 * (enabled modules, the caller's effective permissions, ...).
 *
 * - Concurrent callers share one in-flight request.
 * - A successful answer is reused for `ttlMs`.
 * - Errors are not cached.
 *
 * The returned `get()` resolves to an axios-shaped `{ data }` object so it can
 * replace `axios.get(url)` without touching the callers' `.then` logic.
 */
const registry = [];

export function createCachedGet(url, { ttlMs = 60 * 1000, normalize = (d) => d } = {}) {
  let cached = null; // { data, at }
  let inflight = null;

  const invalidate = () => {
    cached = null;
    inflight = null;
  };

  const get = ({ force = false } = {}) => {
    if (!force && cached && Date.now() - cached.at < ttlMs) {
      return Promise.resolve({ data: cached.data });
    }
    if (!force && inflight) return inflight;
    const p = axios
      .get(url)
      .then((res) => {
        const data = normalize(res.data);
        if (inflight === p) {
          cached = { data, at: Date.now() };
          inflight = null;
        }
        return { data };
      })
      .catch((err) => {
        if (inflight === p) inflight = null;
        throw err;
      });
    inflight = p;
    return p;
  };

  registry.push(invalidate);
  return { get, invalidate };
}

/** Drop every shared GET cache (call on login / logout). */
export function invalidateAllCachedGets() {
  registry.forEach((fn) => fn());
}
