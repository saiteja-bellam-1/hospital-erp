import React, { useEffect, useState } from 'react';
import { Link } from 'react-router-dom';
import {
  Dialog, DialogContent, DialogFooter, DialogHeader, DialogTitle,
} from '../../../../components/ui/dialog';
import { Button } from '../../../../components/ui/button';
import PdfPages from '../../../../components/print/PdfPages';
import { fetchPrintable } from '../../../../utils/printPdf';
import { CheckCircle2, Eye, Loader2, RefreshCw } from 'lucide-react';

/**
 * Inline PDF preview before the doctor marks a discharge summary ready for print.
 * Letterhead follows hospital Print Settings (resolved server-side), same as bills/reports.
 */
export default function DischargeSummaryPdfPreviewDialog({
  open,
  onClose,
  admissionId,
  admissionLabel = '',
  confirmLabel = 'Confirm & mark ready for print',
  onConfirm,
  confirming = false,
}) {
  const [blob, setBlob] = useState(null);
  const [loading, setLoading] = useState(false);
  const [error, setError] = useState('');
  const [refresh, setRefresh] = useState(0);

  useEffect(() => {
    setBlob(null);
    setError('');
    if (!open || !admissionId) return undefined;
    let cancelled = false;
    setLoading(true);
    fetchPrintable({ path: `/api/inpatient/admissions/${admissionId}/discharge-summary/pdf/preview` })
      .then((doc) => { if (!cancelled) setBlob(doc.blob); })
      .catch((err) => { if (!cancelled) setError(err.message); })
      .finally(() => { if (!cancelled) setLoading(false); });
    return () => { cancelled = true; };
  }, [open, admissionId, refresh]);

  const handleClose = () => onClose?.();

  return (
    <Dialog open={open} onOpenChange={(v) => !v && handleClose()}>
      <DialogContent className="max-w-4xl max-h-[92vh] flex flex-col overflow-hidden">
        <DialogHeader>
          <DialogTitle className="flex items-center gap-2">
            <Eye className="h-5 w-5" />
            Preview discharge summary
            {admissionLabel && (
              <span className="text-sm font-normal text-gray-500">— {admissionLabel}</span>
            )}
          </DialogTitle>
        </DialogHeader>

        <div className="flex-1 min-h-0 flex flex-col gap-3">
          <div className="flex flex-wrap items-center gap-4 text-sm">
            <p className="text-xs text-muted-foreground">
              Letterhead and top gap follow{' '}
              <Link to="/dashboard/print-settings" className="underline hover:text-foreground">
                Customisations
              </Link>
              {' '}(Discharge Summary).
            </p>
            <Button
              type="button"
              size="sm"
              variant="outline"
              disabled={loading || confirming}
              onClick={() => setRefresh((n) => n + 1)}
            >
              {loading ? <Loader2 className="h-3.5 w-3.5 mr-1 animate-spin" />
                : <RefreshCw className="h-3.5 w-3.5 mr-1" />}
              Refresh
            </Button>
            <span className="text-xs text-gray-500">
              Draft previews show a DRAFT watermark until you confirm.
            </span>
          </div>

          <PdfPages
            blob={blob}
            loading={loading}
            emptyText={error || 'Preview could not be loaded. Use Refresh or go back and save the draft again.'}
            className="h-[50vh]"
          />
        </div>

        <DialogFooter className="gap-2 flex-wrap sm:justify-between border-t pt-3">
          <Button variant="outline" onClick={handleClose} disabled={confirming}>
            Back to edit
          </Button>
          <Button onClick={onConfirm} disabled={loading || confirming || !blob}>
            {confirming
              ? <><Loader2 className="h-4 w-4 mr-1 animate-spin" /> Finalizing…</>
              : <><CheckCircle2 className="h-4 w-4 mr-1" /> {confirmLabel}</>}
          </Button>
        </DialogFooter>
      </DialogContent>
    </Dialog>
  );
}
