import axios from 'axios';

/**
 * Printing for the whole app. Nothing here opens a browser tab:
 *
 *   printPdfFromUrl(pathOrBlobUrl)  → preview inside the ERP, printed from there
 *   printPayload({ html | blob })   → send to the printer dialog, once
 *
 * Sheets (A4/A5) print from their PDF. Rolls (labels, 80/58 mm bills) print from
 * an HTML page with an exact @page size: Chrome rescales a PDF to whatever
 * paper the driver reports, which ruins barcodes and shrinks receipts.
 */

const CLEANUP_DELAY_MS = 60_000;
const PAPER_STORAGE_KEY = 'kthealth.printPaper';

export const PAPER_LABELS = {
  standard: 'A4 / A5 sheet',
  '80mm': '80 mm roll',
  '58mm': '58 mm roll',
};

async function errorFromResponse(data, fallback) {
  try {
    const text = data instanceof Blob ? await data.text() : String(data || '');
    const { detail } = JSON.parse(text);
    if (typeof detail === 'string') return detail;
    if (typeof detail?.message === 'string') return detail.message;
  } catch { /* not JSON */ }
  return fallback;
}

/**
 * Fetch a printable document.
 * source: { path, method, body, params } or { path: 'blob:…' }
 * Resolves { blob, html, paper, papers, kind, headers }; rejects with a readable message.
 */
export async function fetchPrintable(source, extraParams = {}) {
  const { path, method = 'get', body, params } = source;
  if (path.startsWith('blob:')) {
    const blob = await (await fetch(path)).blob();
    return { blob, html: null, paper: 'standard', papers: [], kind: null, headers: {} };
  }
  let res;
  try {
    res = await axios.request({
      url: path,
      method,
      data: method.toLowerCase() === 'get' ? undefined : body,
      params: { ...(params || {}), ...extraParams, _v: Date.now() },
      responseType: 'blob',
    });
  } catch (err) {
    throw new Error(await errorFromResponse(
      err.response?.data,
      err.response ? 'Could not create the document' : 'Could not reach the server',
    ));
  }
  const type = res.headers['content-type'] || '';
  const isHtml = type.includes('text/html');
  const isPdf = type.includes('application/pdf')
    || (await res.data.slice(0, 5).text()).startsWith('%PDF');
  if (!isHtml && !isPdf) {
    throw new Error(await errorFromResponse(res.data, 'The server did not return a printable document'));
  }
  return {
    blob: isHtml ? null : res.data,
    html: isHtml ? await res.data.text() : null,
    paper: res.headers['x-print-paper'] || 'standard',
    papers: (res.headers['x-print-papers'] || '').split(',').filter(Boolean),
    kind: res.headers['x-print-document'] || null,
    headers: res.headers,
  };
}

/** Bill paper picked on this computer, per kind of document. */
export function rememberedPaper(kind) {
  try {
    return kind ? JSON.parse(localStorage.getItem(PAPER_STORAGE_KEY) || '{}')[kind] || null : null;
  } catch {
    return null;
  }
}

export function rememberPaper(kind, paper) {
  if (!kind) return;
  try {
    const all = JSON.parse(localStorage.getItem(PAPER_STORAGE_KEY) || '{}');
    localStorage.setItem(PAPER_STORAGE_KEY, JSON.stringify({ ...all, [kind]: paper }));
  } catch { /* private mode: the choice simply lasts for this print */ }
}

/**
 * Open the system print dialog for one document, through a hidden frame.
 * @param {{html?: string, blob?: Blob}} payload
 * @returns {Promise<void>} rejects with a readable message
 */
export function printPayload({ html, blob }) {
  return new Promise((resolve, reject) => {
    const iframe = document.createElement('iframe');
    // Off-screen but laid out: display:none prints blank pages on Windows.
    iframe.style.cssText = 'position:fixed;right:0;bottom:0;width:1px;height:1px;border:0;opacity:0;pointer-events:none;';
    iframe.setAttribute('aria-hidden', 'true');
    iframe.tabIndex = -1;
    const url = html ? null : URL.createObjectURL(new Blob([blob], { type: 'application/pdf' }));

    let started = false;
    const cleanup = () => {
      iframe.remove();
      if (url) URL.revokeObjectURL(url);
    };
    const start = () => {
      if (started) return;
      started = true;
      clearTimeout(slowLoad);
      // Give the PDF viewer / fonts a moment to finish laying out.
      setTimeout(() => {
        try {
          iframe.contentWindow.focus();
          iframe.contentWindow.print();
          // The PDF viewer needs its frame until spooling ends.
          setTimeout(cleanup, CLEANUP_DELAY_MS);
          resolve();
        } catch (err) {
          console.error('printPayload failed', err);
          cleanup();
          reject(new Error('The print dialog could not be opened'));
        }
      }, html ? 100 : 500);
    };
    // Some browsers never fire onload for a PDF in a hidden frame.
    const slowLoad = setTimeout(start, 10_000);
    iframe.onload = start;
    if (html) iframe.srcdoc = html;
    else iframe.src = url;
    document.body.appendChild(iframe);
  });
}

// ---------------------------------------------------------------------------
// In-app preview (see components/print/PrintPreviewHost.js, mounted in App)
// ---------------------------------------------------------------------------

let openPreview = null;

export function registerPrintPreviewHost(handler) {
  openPreview = handler;
  return () => { if (openPreview === handler) openPreview = null; };
}

/**
 * Show a document in the ERP's print preview.
 *
 * Accepts an API path ("/api/…/pdf"; auth and letterhead are resolved by the
 * server — do not pass include_header unless overriding the hospital default)
 * or a blob: URL. Prefer the path: a blob cannot be switched to receipt paper.
 *
 * @param {string} urlOrPath
 * @param {object} [options]
 *   params {object}    extra query params
 *   method/body        for documents generated by POST
 *   title, filename    preview heading, download name
 *   whatsapp           { kind, phone, patientName, patientId, context } adds a WhatsApp button
 *   onError {function(string)}
 * @returns {Promise<boolean>} true once the preview is showing
 */
export const printPdfFromUrl = async (urlOrPath, options = {}) => {
  if (!urlOrPath) return false;
  const { params, method, body, title, filename, whatsapp, onError } = options;
  const source = { path: urlOrPath, params, method, body };
  try {
    const first = await loadForPreview(source);
    if (!openPreview) {
      await printPayload(first);
      return true;
    }
    openPreview({
      // A blob: URL may be revoked by the caller straight after this returns.
      source: urlOrPath.startsWith('blob:') ? { blob: first.blob } : source,
      first,
      title,
      filename,
      whatsapp,
    });
    return true;
  } catch (err) {
    console.error('printPdfFromUrl failed', err);
    if (onError) onError(err.message);
    return false;
  }
};

/** Fetch as PDF, on the paper this computer last used for this kind of bill. */
export async function loadForPreview(source, params = {}) {
  const loaded = await fetchPrintable(source, params);
  const wanted = params.paper ? null : rememberedPaper(loaded.kind);
  if (!wanted || wanted === loaded.paper || !loaded.papers.includes(wanted)) return loaded;
  return fetchPrintable(source, { ...params, paper: wanted });
}
