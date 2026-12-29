import React from 'react';
import { Download, Loader2, MessageCircle, Printer } from 'lucide-react';
import { Button } from '../ui/button';
import { Select, SelectContent, SelectItem, SelectTrigger, SelectValue } from '../ui/select';
import WhatsAppSendDialog from '../WhatsAppSendDialog';
import useWhatsAppStatus from '../../hooks/useWhatsAppStatus';
import PdfPages from './PdfPages';
import { pdfToRollHtml } from '../../utils/pdfRender';
import {
  PAPER_LABELS, fetchPrintable, loadForPreview, printPayload, rememberPaper,
} from '../../utils/printPdf';

const ROLL_MAX_WIDTH_MM = 120;

/**
 * Preview + print of one server document, inside the ERP.
 *
 * source     { path, params, method, body } — or { blob } when no path exists
 * first      result already fetched by the caller (skips the first request)
 * whatsapp   { kind, phone, patientName, patientId, context } | null
 * fixedPaper always the server's paper: no picker, ignore this computer's last choice
 * children   extra controls for the toolbar (e.g. the letterhead tick box)
 * onClose    shows a Close button
 */
export default function DocumentPreview({
  source, first = null, filename = 'document.pdf', whatsapp = null, onClose, onPrinted,
  previewClassName = 'h-[58vh]', autoFocusPrint = false, fixedPaper = false, children,
}) {
  const wa = useWhatsAppStatus();
  const [doc, setDoc] = React.useState(first);
  const [paper, setPaper] = React.useState(first?.paper || null);
  const [page, setPage] = React.useState(null);
  const [loading, setLoading] = React.useState(false);
  const [printing, setPrinting] = React.useState(false);
  const [error, setError] = React.useState('');
  const [waOpen, setWaOpen] = React.useState(false);
  const firstRef = React.useRef(first);

  // Callers build `source` inline; compare by content.
  const sourceKey = source?.blob ? source.blob : JSON.stringify(source || null);
  const sourceRef = React.useRef(source);
  sourceRef.current = source;

  React.useEffect(() => {
    const current = sourceRef.current;
    if (firstRef.current) { // already loaded by printPdfFromUrl
      firstRef.current = null;
      return undefined;
    }
    if (current?.blob) {
      setDoc({ blob: current.blob, paper: 'standard', papers: [], kind: null });
      return undefined;
    }
    if (!current?.path) {
      setDoc(null);
      return undefined;
    }
    let cancelled = false;
    setLoading(true);
    setError('');
    (fixedPaper ? fetchPrintable(current) : loadForPreview(current, paper ? { paper } : {}))
      .then((next) => {
        if (cancelled) return;
        setDoc(next);
      })
      .catch((err) => {
        if (cancelled) return;
        setDoc(null);
        setError(err.message);
      })
      .finally(() => { if (!cancelled) setLoading(false); });
    return () => { cancelled = true; };
  }, [sourceKey, paper, fixedPaper]);

  const papers = fixedPaper ? [] : doc?.papers || [];
  const choosePaper = (next) => {
    rememberPaper(doc?.kind, next);
    setPaper(next);
  };

  const print = async () => {
    if (!doc) return;
    setPrinting(true);
    setError('');
    try {
      const isRoll = page && page.width_mm < ROLL_MAX_WIDTH_MM;
      if (doc.paper !== 'standard' && source?.path) {
        await printPayload(await fetchPrintable(source, { paper: doc.paper, format: 'html' }));
      } else if (isRoll) {
        await printPayload({ html: await pdfToRollHtml(doc.blob) });
      } else {
        await printPayload({ blob: doc.blob });
      }
      onPrinted?.();
    } catch (err) {
      setError(err.message);
    } finally {
      setPrinting(false);
    }
  };

  const download = () => {
    const url = URL.createObjectURL(doc.blob);
    const a = document.createElement('a');
    a.href = url;
    a.download = filename;
    a.click();
    setTimeout(() => URL.revokeObjectURL(url), 10_000);
  };

  // Patients read WhatsApp files on a phone or reprint them: always the full sheet.
  const whatsappFile = async () => {
    if (!doc) return null;
    if (doc.paper === 'standard' || !source?.path) return doc.blob;
    return (await fetchPrintable(source, { paper: 'standard' })).blob;
  };

  const onKeyDown = (e) => {
    if ((e.ctrlKey || e.metaKey) && e.key.toLowerCase() === 'p') {
      e.preventDefault();
      print();
    }
  };

  const ready = Boolean(doc?.blob) && !loading;
  return (
    <div className="flex flex-col gap-3" onKeyDown={onKeyDown}>
      {(papers.length > 1 || children || page) && (
        <div className="flex flex-wrap items-center gap-x-4 gap-y-2 text-sm">
          {papers.length > 1 && (
            <div className="flex items-center gap-2">
              <span className="text-muted-foreground">Paper</span>
              <Select value={doc.paper} onValueChange={choosePaper}>
                <SelectTrigger className="h-8 w-40" aria-label="Paper"><SelectValue /></SelectTrigger>
                <SelectContent>
                  {papers.map((p) => <SelectItem key={p} value={p}>{PAPER_LABELS[p] || p}</SelectItem>)}
                </SelectContent>
              </Select>
            </div>
          )}
          {children}
          {page && (
            <span className="text-xs text-muted-foreground">
              {page.count} page{page.count === 1 ? '' : 's'} · {Math.round(page.width_mm)} × {Math.round(page.height_mm)} mm
            </span>
          )}
        </div>
      )}
      <PdfPages blob={doc?.blob || null} loading={loading} onPages={setPage} className={previewClassName} emptyText={error || 'Nothing to preview'} />
      {error && doc && <p role="alert" className="text-sm text-red-600">{error}</p>}
      <div className="flex flex-wrap justify-end gap-2">
        {onClose && <Button type="button" variant="ghost" onClick={onClose}>Close</Button>}
        {whatsapp && wa.available && (
          <Button type="button" variant="outline" disabled={!ready} onClick={() => setWaOpen(true)} className="border-green-300 text-green-700 hover:bg-green-50">
            <MessageCircle className="mr-2 h-4 w-4" /> WhatsApp
          </Button>
        )}
        <Button type="button" variant="outline" disabled={!ready} onClick={download}>
          <Download className="mr-2 h-4 w-4" /> Download
        </Button>
        <Button type="button" disabled={!ready || printing} onClick={print} autoFocus={autoFocusPrint} className="bg-blue-600 hover:bg-blue-700">
          {printing ? <Loader2 className="mr-2 h-4 w-4 animate-spin" /> : <Printer className="mr-2 h-4 w-4" />} Print
        </Button>
      </div>
      {whatsapp && (
        <WhatsAppSendDialog open={waOpen} onClose={() => setWaOpen(false)} filename={filename} getFile={whatsappFile} {...whatsapp} />
      )}
    </div>
  );
}
