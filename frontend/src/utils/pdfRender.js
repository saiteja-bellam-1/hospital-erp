/** pdf.js, loaded on first use and served from our own bundle (works offline). */

let pdfjsPromise = null;

function loadPdfjs() {
  if (!pdfjsPromise) {
    pdfjsPromise = import('pdfjs-dist/legacy/build/pdf').then((mod) => {
      const pdfjs = mod.default || mod;
      // `new Worker(new URL(…))` makes webpack bundle the worker. As a bare URL,
      // Babel rewrites the file and the browser cannot run it.
      const port = new Worker(new URL('pdfjs-dist/legacy/build/pdf.worker.min.js', import.meta.url));
      // One worker of our own: pdf.js would otherwise stop the shared one
      // whenever any document closes, breaking a preview that is still loading.
      return { pdfjs, worker: new pdfjs.PDFWorker({ port }) };
    }).catch((err) => {
      pdfjsPromise = null; // allow a retry after a failed chunk load
      throw err;
    });
  }
  return pdfjsPromise;
}

export const PT_TO_MM = 25.4 / 72;

export async function openPdf(blob) {
  const [{ pdfjs, worker }, data] = await Promise.all([loadPdfjs(), blob.arrayBuffer()]);
  return pdfjs.getDocument({ data, worker, isEvalSupported: false }).promise;
}

/** Draw one page into a canvas. scale 1 = 72 dpi. Returns the render task. */
export function drawPage(page, canvas, scale) {
  const viewport = page.getViewport({ scale });
  canvas.width = Math.ceil(viewport.width);
  canvas.height = Math.ceil(viewport.height);
  return page.render({ canvasContext: canvas.getContext('2d'), viewport });
}

/** A roll-sized PDF we only have as a blob → HTML with an exact @page size. */
export async function pdfToRollHtml(blob) {
  const doc = await openPdf(blob);
  const pages = [];
  let width = 0;
  let height = 0;
  for (let n = 1; n <= doc.numPages; n += 1) {
    const page = await doc.getPage(n);
    const base = page.getViewport({ scale: 1 });
    width = base.width * PT_TO_MM;
    height = Math.max(height, base.height * PT_TO_MM);
    const canvas = document.createElement('canvas');
    // 600 dpi, less for slips long enough to exceed the canvas limit.
    await drawPage(page, canvas, Math.min(600 / 72, 16000 / base.height)).promise;
    pages.push(`<img src="${canvas.toDataURL('image/png')}" style="width:${base.width * PT_TO_MM}mm">`);
  }
  doc.destroy();
  return `<!DOCTYPE html><html><head><style>
    @page { size: ${width.toFixed(3)}mm ${height.toFixed(3)}mm; margin: 0; }
    html, body { margin: 0; }
    div { height: ${(height - 0.4).toFixed(3)}mm; overflow: hidden; break-after: page; }
    div:last-child { break-after: auto; }
    img { display: block; }
  </style></head><body>${pages.map((p) => `<div>${p}</div>`).join('')}</body></html>`;
}
