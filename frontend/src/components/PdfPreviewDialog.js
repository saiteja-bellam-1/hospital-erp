import React, { useEffect, useState } from 'react';
import { Dialog, DialogContent, DialogHeader, DialogTitle } from './ui/dialog';
import DocumentPreview from './print/DocumentPreview';
import {
  resolveIncludeHeaderForReport,
  usePdfPrintSettings,
} from '../hooks/usePdfPrintSettings';

/**
 * PDF preview dialog — letterhead follows Print Settings (server-side), with an
 * optional per-print letterhead toggle.
 *
 * Props:
 *   open     boolean
 *   onClose  fn
 *   title    string
 *   path     string — API path to GET
 *   params   object — extra query params
 *   filename string — optional download filename (defaults to document.pdf)
 *   letterheadReportType string|null — when set (e.g. "lab_report"), show
 *     Include letterhead checkbox that re-fetches with include_header
 *   whatsapp object|null — { kind, phone, patientName, patientId, context }. When set and
 *     WhatsApp is enabled + linked, shows a "WhatsApp" button that sends this PDF.
 */
const PdfPreviewDialog = ({
  open,
  onClose,
  title = 'PDF Preview',
  path,
  params = {},
  filename = 'document.pdf',
  letterheadReportType = null,
  whatsapp = null,
}) => {
  const { settings, isLoading: settingsLoading } = usePdfPrintSettings();
  const [includeHeader, setIncludeHeader] = useState(true);
  const [headerInitialized, setHeaderInitialized] = useState(false);

  // Seed the letterhead checkbox once per open from Print Settings — do not
  // reset if settings cache identity changes after the user toggles.
  useEffect(() => {
    if (!open || !letterheadReportType) {
      setHeaderInitialized(false);
      return;
    }
    if (headerInitialized) return;
    if (settings == null && settingsLoading) return;
    setIncludeHeader(resolveIncludeHeaderForReport(settings, letterheadReportType));
    setHeaderInitialized(true);
  }, [open, letterheadReportType, settings, settingsLoading, headerInitialized]);

  const ready = open && path && (!letterheadReportType || headerInitialized);
  const source = ready ? {
    path,
    params: {
      ...params,
      // Explicit strings — some serializers drop boolean `false` from query strings.
      ...(letterheadReportType ? { include_header: includeHeader ? 'true' : 'false' } : {}),
    },
  } : null;

  return (
    <Dialog open={open} onOpenChange={(v) => { if (!v) onClose?.(); }}>
      <DialogContent className="max-w-4xl" formNav={false} aria-describedby={undefined}>
        <DialogHeader>
          <DialogTitle>{title}</DialogTitle>
        </DialogHeader>
        <DocumentPreview source={source} filename={filename} whatsapp={whatsapp} onClose={onClose}>
          {letterheadReportType && (
            <label className="inline-flex cursor-pointer select-none items-center gap-2 text-sm">
              <input
                type="checkbox"
                className="h-4 w-4 rounded border-gray-300"
                checked={includeHeader}
                onChange={(e) => setIncludeHeader(e.target.checked)}
              />
              Include letterhead
            </label>
          )}
        </DocumentPreview>
      </DialogContent>
    </Dialog>
  );
};

export default PdfPreviewDialog;
