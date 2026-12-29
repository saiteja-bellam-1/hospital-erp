import React from 'react';
import { Eye } from 'lucide-react';
import { Button } from '../ui/button';
import { Card, CardContent, CardHeader, CardTitle } from '../ui/card';
import { Input } from '../ui/input';
import { Label } from '../ui/label';
import { Select, SelectContent, SelectItem, SelectTrigger, SelectValue } from '../ui/select';
import { PAPER_LABELS } from '../../utils/printPdf';

const PAPERS = Object.keys(PAPER_LABELS);

/** Hospital default paper for bills, per-document exceptions, receipt options. */
export default function BillPaperSettings({ value, reports, onChange, onPreview }) {
  const overrides = value.overrides || {};
  const receipt = value.receipt || {};
  const setReceipt = (patch) => onChange({ ...value, receipt: { ...receipt, ...patch } });
  const setOverride = (key, paper) => {
    const next = { ...overrides };
    if (paper === 'inherit') delete next[key];
    else next[key] = paper;
    onChange({ ...value, overrides: next });
  };
  const usesRoll = value.default !== 'standard' || Object.values(overrides).some((p) => p !== 'standard');

  return (
    <Card>
      <CardHeader>
        <CardTitle className="text-lg">Bill paper</CardTitle>
      </CardHeader>
      <CardContent className="space-y-4">
        <div role="radiogroup" aria-label="Default bill paper" className="grid gap-2 sm:grid-cols-3">
          {PAPERS.map((paper) => (
            <label
              key={paper}
              className={`flex cursor-pointer items-center gap-2 rounded-lg border p-3 text-sm ${value.default === paper ? 'border-blue-600 bg-blue-50' : 'hover:bg-slate-50'}`}
            >
              <input type="radio" name="bill-paper" checked={value.default === paper} onChange={() => onChange({ ...value, default: paper })} />
              <span className="font-medium">{PAPER_LABELS[paper]}</span>
            </label>
          ))}
        </div>
        <p className="text-xs text-muted-foreground">
          The print preview can switch paper for a single bill. A computer remembers its last choice for
          each kind of bill, so a counter with a receipt printer and an office with an A4 printer can
          both use this hospital&apos;s default.
        </p>

        <div className="divide-y rounded-lg border">
          {reports.map((report) => (
            <div key={report.key} className="flex flex-wrap items-center gap-2 px-3 py-2 text-sm">
              <span className="min-w-[10rem] flex-1">{report.label}</span>
              <Select value={overrides[report.key] || 'inherit'} onValueChange={(v) => setOverride(report.key, v)}>
                <SelectTrigger className="h-8 w-48" aria-label={`Paper for ${report.label}`}><SelectValue /></SelectTrigger>
                <SelectContent>
                  <SelectItem value="inherit">Default ({PAPER_LABELS[value.default]})</SelectItem>
                  {PAPERS.map((p) => <SelectItem key={p} value={p}>{PAPER_LABELS[p]}</SelectItem>)}
                </SelectContent>
              </Select>
              <Button type="button" variant="ghost" size="sm" onClick={() => onPreview(report.key, report.label)}>
                <Eye className="mr-1 h-4 w-4" /> Preview
              </Button>
            </div>
          ))}
        </div>

        {usesRoll && (
          <div className="grid gap-4 sm:grid-cols-2">
            <div>
              <Label htmlFor="receipt-footer" className="text-xs">Closing line on receipts</Label>
              <Input id="receipt-footer" maxLength={200} value={receipt.footer_text ?? ''} onChange={(e) => setReceipt({ footer_text: e.target.value })} />
            </div>
            <div>
              <Label htmlFor="receipt-feed" className="text-xs">Blank paper after the bill (mm)</Label>
              <Input id="receipt-feed" type="number" min={0} max={40} value={receipt.feed_mm ?? 8} onChange={(e) => setReceipt({ feed_mm: e.target.value })} />
              <p className="mt-1 text-xs text-muted-foreground">Increase this if the cutter trims the last line.</p>
            </div>
            <label className="flex cursor-pointer items-center gap-2 text-sm">
              <input type="checkbox" checked={!!receipt.show_logo} onChange={(e) => setReceipt({ show_logo: e.target.checked })} />
              Print the hospital logo on receipts
            </label>
          </div>
        )}
      </CardContent>
    </Card>
  );
}
