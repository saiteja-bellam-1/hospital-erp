import React from 'react';
import { Dialog, DialogContent, DialogHeader, DialogTitle } from '../ui/dialog';
import { Button } from '../ui/button';
import { Input } from '../ui/input';
import LabelPrintPanel from '../labels/LabelPrintPanel';

const BULK_LABEL_PATH = '/api/pharmacy/inventory/labels.pdf';
const REPRINT = { reprint: true };
const MAX_STICKERS = 1000; // MAX_LABELS_PER_JOB on the server

/** Build printable label rows from purchase line items. */
export function buildPurchaseLabelLines(items, medicineLookup = {}) {
  return (items || []).map((it, idx) => {
    const inventoryId = it.inventory_id ?? it.inventoryId ?? null;
    const medicineName = it.medicine_name
      || medicineLookup[it.medicine_id]?.name
      || (it.medicine_id ? `Medicine #${it.medicine_id}` : 'Unknown');
    return {
      key: inventoryId || `line-${idx}`,
      inventoryId,
      medicineName,
      batchNumber: it.batch_number || '—',
      lineNumber: idx + 1,
      received: Math.round(Number(it.quantity) || 0),
    };
  });
}

const toCount = (value) => Math.max(0, Math.floor(Number(value) || 0));

/** Print batch stickers for a confirmed purchase, with a sticker count per batch. */
export default function PurchaseLabelsDialog({ open, onClose, title = 'Print batch labels', lines = [] }) {
  const printable = React.useMemo(() => lines.filter((l) => l.inventoryId), [lines]);
  const [counts, setCounts] = React.useState({});

  React.useEffect(() => { if (!open) setCounts({}); }, [open]);

  const countFor = (line) => (counts[line.inventoryId] === undefined ? 1 : counts[line.inventoryId]);
  const chosen = printable.filter((l) => toCount(countFor(l)) > 0);
  const total = chosen.reduce((sum, l) => sum + toCount(countFor(l)), 0);
  const body = {
    inventory_ids: chosen.map((l) => l.inventoryId),
    quantities: chosen.map((l) => toCount(countFor(l))),
  };
  const setAll = (value) => setCounts(Object.fromEntries(printable.map((l) => [l.inventoryId, value(l)])));
  const hasReceived = printable.some((l) => l.received > 0);

  return (
    <Dialog open={open} onOpenChange={(v) => !v && onClose?.()}>
      <DialogContent className="max-w-4xl" formNav={false} aria-describedby={undefined}>
        <DialogHeader>
          <DialogTitle>{title}</DialogTitle>
        </DialogHeader>
        {printable.length === 0 ? (
          <p className="text-sm text-muted-foreground">
            No batch labels are linked to this purchase yet. Confirm the purchase first, or check
            that each line has a stock batch.
          </p>
        ) : (
          <LabelPrintPanel
            path={total > 0 && total <= MAX_STICKERS ? BULK_LABEL_PATH : null}
            params={REPRINT}
            body={body}
            labelKind="pharmacy"
            filename="purchase_labels.pdf"
            onClose={onClose}
          >
            <div className="rounded-lg border">
              <div className="flex flex-wrap items-center justify-between gap-2 border-b bg-muted/30 px-3 py-1.5 text-xs">
                <span className="font-medium text-muted-foreground">
                  {total} sticker{total === 1 ? '' : 's'} for {chosen.length} of {printable.length} batch{printable.length === 1 ? '' : 'es'}
                </span>
                <span className="flex gap-1">
                  <Button type="button" size="sm" variant="ghost" className="h-7 text-xs" onClick={() => setAll(() => 1)}>1 each</Button>
                  {hasReceived && (
                    <Button type="button" size="sm" variant="ghost" className="h-7 text-xs" onClick={() => setAll((l) => l.received)}>Quantity received</Button>
                  )}
                  <Button type="button" size="sm" variant="ghost" className="h-7 text-xs" onClick={() => setAll(() => 0)}>None</Button>
                </span>
              </div>
              <ul className="max-h-44 divide-y overflow-y-auto text-sm">
                {lines.map((line) => (
                  <li key={line.key} className="flex items-center gap-3 px-3 py-1.5">
                    <span className="min-w-0 flex-1">
                      <span className="block truncate font-medium">{line.lineNumber}. {line.medicineName}</span>
                      <span className="font-mono text-xs text-muted-foreground">Batch {line.batchNumber}</span>
                    </span>
                    {line.inventoryId ? (
                      <Input
                        type="number"
                        min={0}
                        step={1}
                        className="h-8 w-20"
                        aria-label={`Stickers for ${line.medicineName}, batch ${line.batchNumber}`}
                        value={countFor(line)}
                        onChange={(e) => setCounts((prev) => ({ ...prev, [line.inventoryId]: e.target.value }))}
                      />
                    ) : (
                      <span className="text-xs text-amber-700">No stock batch linked</span>
                    )}
                  </li>
                ))}
              </ul>
              {(total === 0 || total > MAX_STICKERS) && (
                <p role="alert" className="border-t px-3 py-1.5 text-sm text-red-600">
                  {total === 0 ? 'Enter at least one sticker.' : `That is ${total} stickers. Print at most ${MAX_STICKERS} at a time.`}
                </p>
              )}
            </div>
          </LabelPrintPanel>
        )}
      </DialogContent>
    </Dialog>
  );
}
