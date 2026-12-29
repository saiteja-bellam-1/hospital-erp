/** Readable message from an axios error; 422 details arrive as an array. */
export function apiErrorText(err, fallback) {
  const detail = err?.response?.data?.detail;
  return typeof detail === 'string' ? detail : fallback;
}
