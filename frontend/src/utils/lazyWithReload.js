import { lazy } from 'react';

const RELOAD_FLAG = 'chunk_reload_attempted';

/**
 * React.lazy wrapper that recovers from a stale bundle: if a code-split chunk
 * fails to load (typically right after an app upgrade, when an open tab still
 * references old chunk hashes), reload the page once to pick up the new build.
 */
export default function lazyWithReload(factory) {
  return lazy(() =>
    factory()
      .then((mod) => {
        try { sessionStorage.removeItem(RELOAD_FLAG); } catch { /* ignore */ }
        return mod;
      })
      .catch((err) => {
        const isChunkError = /Loading chunk|ChunkLoadError|Loading CSS chunk/i.test(
          `${err?.name || ''} ${err?.message || ''}`,
        );
        let alreadyTried = false;
        try { alreadyTried = sessionStorage.getItem(RELOAD_FLAG) === '1'; } catch { /* ignore */ }
        if (isChunkError && !alreadyTried) {
          try { sessionStorage.setItem(RELOAD_FLAG, '1'); } catch { /* ignore */ }
          window.location.reload();
          return new Promise(() => {}); // keep Suspense fallback until reload
        }
        throw err;
      }),
  );
}
