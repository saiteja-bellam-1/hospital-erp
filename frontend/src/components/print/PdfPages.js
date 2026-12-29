import React from 'react';
import { Loader2 } from 'lucide-react';
import { PT_TO_MM, drawPage, openPdf } from '../../utils/pdfRender';

const MAX_PAGES = 60;
// CSS pixels per point at 100 %.
const CSS_PER_PT = 96 / 72;

function PdfPage({ doc, number, width, onSize }) {
  const canvasRef = React.useRef(null);
  const [cssWidth, setCssWidth] = React.useState(null);

  React.useEffect(() => {
    let task = null;
    let cancelled = false;
    (async () => {
      const page = await doc.getPage(number);
      if (cancelled || !canvasRef.current) return;
      const base = page.getViewport({ scale: 1 });
      const shown = width(base.width * CSS_PER_PT);
      setCssWidth(shown);
      onSize?.(number, { width_mm: base.width * PT_TO_MM, height_mm: base.height * PT_TO_MM });
      const scale = Math.min(
        (shown / base.width) * Math.max(2, window.devicePixelRatio || 1),
        8000 / base.height,
      );
      task = drawPage(page, canvasRef.current, scale);
      await task.promise;
    })().catch((err) => {
      if (err?.name !== 'RenderingCancelledException' && !cancelled) console.error('PDF page failed', err);
    });
    return () => {
      cancelled = true;
      task?.cancel();
    };
  }, [doc, number, width, onSize]);

  return (
    <canvas
      ref={canvasRef}
      data-pdf-page={number}
      className="mx-auto block h-auto max-w-full bg-white shadow"
      style={cssWidth ? { width: cssWidth } : undefined}
    />
  );
}

/**
 * PDF pages drawn inside our own page — no browser PDF viewer, toolbar or tab.
 *
 * blob      Blob | null
 * zoom      'fit' (whole width, small paper enlarged up to 2×) or a number (1 = actual size)
 * onPages   ({ count, width_mm, height_mm }) => void
 */
export default function PdfPages({ blob, zoom = 'fit', loading = false, emptyText = 'Nothing to preview', className = '', onPages }) {
  const boxRef = React.useRef(null);
  const [doc, setDoc] = React.useState(null);
  const [error, setError] = React.useState('');
  const [boxWidth, setBoxWidth] = React.useState(0);

  React.useEffect(() => {
    if (!boxRef.current) return undefined;
    const observer = new ResizeObserver(([entry]) => setBoxWidth(Math.floor(entry.contentRect.width)));
    observer.observe(boxRef.current);
    return () => observer.disconnect();
  }, []);

  React.useEffect(() => {
    let cancelled = false;
    let opened = null;
    setError('');
    if (!blob) {
      setDoc(null);
      return undefined;
    }
    openPdf(blob).then((next) => {
      opened = next;
      if (cancelled) next.destroy();
      else setDoc(next);
    }).catch((err) => {
      console.error('PDF preview failed', err);
      if (!cancelled) {
        setDoc(null);
        setError('This document cannot be previewed here. You can still print or download it.');
      }
    });
    return () => {
      cancelled = true;
      opened?.destroy();
    };
  }, [blob]);

  const width = React.useCallback((natural) => {
    if (zoom !== 'fit') return natural * zoom;
    return Math.min(boxWidth, natural * 2, Math.max(natural, 900));
  }, [zoom, boxWidth]);

  const onPagesRef = React.useRef(onPages);
  onPagesRef.current = onPages;
  const count = doc?.numPages || 0;
  const onSize = React.useCallback((number, size) => {
    if (number === 1) onPagesRef.current?.({ count, ...size });
  }, [count]);

  return (
    <div className={`relative overflow-auto rounded-lg border bg-slate-100 p-4 ${className}`}>
      <div ref={boxRef} className="space-y-4">
        {doc && boxWidth > 0 && Array.from({ length: Math.min(count, MAX_PAGES) }, (_, i) => (
          <PdfPage key={`${doc.fingerprints?.[0]}-${i}`} doc={doc} number={i + 1} width={width} onSize={onSize} />
        ))}
        {count > MAX_PAGES && (
          <p className="text-center text-xs text-muted-foreground">
            Showing the first {MAX_PAGES} of {count} pages. All pages print.
          </p>
        )}
      </div>
      {!doc && !loading && (
        <p className="py-16 text-center text-sm text-muted-foreground">{error || (blob ? 'Loading…' : emptyText)}</p>
      )}
      {loading && (
        <div className="absolute inset-0 flex items-center justify-center gap-2 bg-white/60 text-sm text-gray-600">
          <Loader2 className="h-4 w-4 animate-spin" /> Loading…
        </div>
      )}
    </div>
  );
}
