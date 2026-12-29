import React from 'react';
import axios from 'axios';
import { useQueryClient } from '@tanstack/react-query';
import { AlertTriangle, Download, Loader2, Printer, Ruler } from 'lucide-react';
import { Button } from '../ui/button';
import { Input } from '../ui/input';
import { Label } from '../ui/label';
import PdfPages from '../print/PdfPages';
import LabelSizeControls from './LabelSizeControls';
import { printTestLabel } from '../LabelSettingsFields';
import { usePdfPrintSettings } from '../../hooks/usePdfPrintSettings';
import { fetchPrintable, printPayload } from '../../utils/printPdf';
import {
  isThermal, labelLayoutProblem, labelPaperSizeText, labelSettingsKey, layoutToQueryParams, seedLabelPrintLayout,
} from '../../utils/labelPrintLayout';

const PREVIEW_DELAY_MS = 350;

/** Which sticker of the first row to start on, for half-used rolls. */
function StartPicker({ across, value, onChange }) {
  return (
    <div>
      <Label className="text-xs">First free sticker</Label>
      <div role="radiogroup" aria-label="First free sticker" className="flex gap-1">
        {Array.from({ length: across }, (_, i) => i + 1).map((n) => (
          <button
            key={n}
            type="button"
            role="radio"
            aria-checked={value === n}
            aria-label={`Start at sticker ${n}`}
            onClick={() => onChange(n)}
            className={`h-8 w-9 rounded border text-xs ${
              n < value ? 'border-dashed bg-slate-100 text-slate-400'
                : n === value ? 'border-blue-600 bg-blue-600 text-white' : 'bg-white hover:bg-slate-100'}`}
          >
            {n < value ? 'used' : n}
          </button>
        ))}
      </div>
    </div>
  );
}

/**
 * Everything needed to print a set of stickers: size, copies, start position,
 * live preview, print.
 *
 * path        the .pdf label endpoint (its .html twin prints on rolls)
 * params      extra query params
 * body        POST body for batch endpoints, or null for GET
 * labelKind   pharmacy | lab | patient_file
 * children    shown above the preview (e.g. a list of batches)
 */
export default function LabelPrintPanel({ path, params, body = null, labelKind = 'pharmacy', filename = 'label.pdf', onClose, children }) {
  const queryClient = useQueryClient();
  const { settings, isLoading: settingsLoading } = usePdfPrintSettings();
  const [layout, setLayout] = React.useState(null);
  const [copies, setCopies] = React.useState(1);
  const [startSlot, setStartSlot] = React.useState(1);
  const [saveDefault, setSaveDefault] = React.useState(false);
  const [doc, setDoc] = React.useState(null);
  const [page, setPage] = React.useState(null);
  const [loading, setLoading] = React.useState(false);
  const [busy, setBusy] = React.useState(null);
  const [error, setError] = React.useState('');

  // Seed once: a background settings refresh must not undo what was just typed.
  React.useEffect(() => {
    if (layout || settingsLoading) return;
    setLayout(seedLabelPrintLayout(labelKind, settings));
  }, [layout, labelKind, settings, settingsLoading]);

  const thermal = isThermal(layout);
  const across = Math.max(1, Number(layout?.labels_per_row) || 1);
  const slot = thermal ? Math.min(startSlot, across) : 1;
  const problem = layout ? labelLayoutProblem(layout) : '';
  const validCopies = Number.isInteger(copies) && copies >= 1 && copies <= 500;

  const request = React.useMemo(() => (layout && path && !problem && validCopies ? {
    path,
    method: body ? 'post' : 'get',
    body,
    params: { ...(params || {}), ...layoutToQueryParams(layout), copies, start_slot: slot },
  } : null), [path, params, body, layout, problem, copies, slot, validCopies]);
  const requestKey = JSON.stringify(request);
  const requestRef = React.useRef(request);
  requestRef.current = request;

  React.useEffect(() => {
    const current = requestRef.current;
    if (!current) return undefined;
    let cancelled = false;
    setLoading(true);
    const timer = setTimeout(() => {
      fetchPrintable(current, { preview: true })
        .then((next) => { if (!cancelled) { setDoc(next); setError(''); } })
        .catch((err) => { if (!cancelled) { setDoc(null); setError(err.message); } })
        .finally(() => { if (!cancelled) setLoading(false); });
    }, PREVIEW_DELAY_MS);
    return () => {
      cancelled = true;
      clearTimeout(timer);
    };
  }, [requestKey]);

  const run = async (name, action) => {
    setBusy(name);
    setError('');
    try {
      await action();
    } catch (err) {
      setError(err.message);
    } finally {
      setBusy(null);
    }
  };

  const saveAsDefault = async () => {
    try {
      await axios.put('/api/hospital/print-settings', { [labelSettingsKey(labelKind)]: layout });
    } catch (err) {
      const detail = err.response?.data?.detail;
      throw new Error(`Not printed: the size could not be saved. ${typeof detail === 'string' ? detail : ''} Untick "Save this size" to print anyway.`);
    }
    setSaveDefault(false);
    queryClient.invalidateQueries({ queryKey: ['hospital-print-settings'] });
  };

  const print = () => run('print', async () => {
    if (saveDefault) await saveAsDefault();
    const source = thermal ? { ...request, path: request.path.replace(/\.pdf$/, '.html') } : request;
    await printPayload(await fetchPrintable(source));
  });

  const download = () => run('download', async () => {
    const url = URL.createObjectURL((await fetchPrintable(request)).blob);
    const a = document.createElement('a');
    a.href = url;
    a.download = filename;
    a.click();
    setTimeout(() => URL.revokeObjectURL(url), 10_000);
  });

  if (!layout) {
    return <p className="py-12 text-center text-sm text-muted-foreground">Loading…</p>;
  }

  const total = Number(doc?.headers?.['x-label-count']) || 0;
  const symbol = doc?.headers?.['x-label-symbol'];
  const ready = Boolean(request && doc && !loading && !busy);

  return (
    <div className="space-y-3">
      <div className="space-y-3 rounded-lg border bg-slate-50/80 p-3">
        <LabelSizeControls layout={layout} onChange={setLayout} />
        <div className="flex flex-wrap items-end gap-4">
          <div>
            <Label htmlFor="label-copies" className="text-xs">{body ? 'Copies of the set' : 'Copies'}</Label>
            <Input
              id="label-copies"
              type="number"
              min={1}
              max={500}
              className="h-8 w-24 bg-white"
              value={copies}
              onChange={(e) => setCopies(e.target.value === '' ? '' : Number(e.target.value))}
            />
          </div>
          {thermal && across > 1 && <StartPicker across={across} value={slot} onChange={setStartSlot} />}
          <label className="flex cursor-pointer select-none items-center gap-2 pb-1.5 text-xs text-gray-600">
            <input type="checkbox" className="h-3.5 w-3.5" checked={saveDefault} onChange={(e) => setSaveDefault(e.target.checked)} />
            Save this size for every computer
          </label>
        </div>
      </div>

      {children}

      {!problem && symbol === 'none' && (
        <p role="alert" className="flex items-start gap-2 rounded-md border border-red-200 bg-red-50 px-3 py-2 text-sm text-red-800">
          <AlertTriangle className="mt-0.5 h-4 w-4 shrink-0" />
          No scannable code fits this sticker, so only the number is printed. Use a wider sticker, or set Code to Automatic.
        </p>
      )}
      {!problem && symbol === 'qr' && layout.code_type !== 'qr' && (
        <p className="rounded-md border border-amber-200 bg-amber-50 px-3 py-2 text-sm text-amber-900">
          Bars do not fit this sticker, so it carries a QR code. It needs a 2D scanner.
        </p>
      )}

      <PdfPages blob={problem ? null : doc?.blob || null} loading={loading} onPages={setPage} className="h-[34vh]" emptyText="No preview" />

      <p className="text-xs text-muted-foreground">
        {total > 0 && page && !problem && (
          <>{total} sticker{total === 1 ? '' : 's'} on {page.count} {thermal ? (page.count === 1 ? 'row' : 'rows') : (page.count === 1 ? 'sheet' : 'sheets')}. </>
        )}
        In the printer set paper to <span className="font-mono">{labelPaperSizeText(layout)}</span>, margins none, scale 100%.
      </p>
      {(problem || !validCopies || error) && (
        <p role="alert" className="text-sm text-red-600">
          {problem || (!validCopies ? 'Copies must be a whole number from 1 to 500.' : error)}
        </p>
      )}

      <div className="flex flex-wrap justify-end gap-2">
        {onClose && <Button type="button" variant="ghost" onClick={onClose}>Close</Button>}
        <Button type="button" variant="outline" disabled={Boolean(problem || busy)} onClick={() => run('test', () => printTestLabel(layout, labelKind))} title="Prints a ruler and test code in every slot of the row">
          <Ruler className="mr-2 h-4 w-4" /> Test stickers
        </Button>
        <Button type="button" variant="outline" disabled={!ready} onClick={download}>
          <Download className="mr-2 h-4 w-4" /> Download
        </Button>
        <Button type="button" disabled={!ready} onClick={print} className="bg-blue-600 hover:bg-blue-700">
          {busy === 'print' ? <Loader2 className="mr-2 h-4 w-4 animate-spin" /> : <Printer className="mr-2 h-4 w-4" />} Print
        </Button>
      </div>
    </div>
  );
}
