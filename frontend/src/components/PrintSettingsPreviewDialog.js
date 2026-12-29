import React, { useEffect, useMemo, useState } from 'react';
import { Dialog, DialogContent, DialogHeader, DialogTitle } from './ui/dialog';
import DocumentPreview from './print/DocumentPreview';

const REFRESH_DELAY_MS = 500;

function gapProblem(settings) {
  const bad = (value) => {
    const n = parseFloat(value ?? 0);
    return Number.isNaN(n) || n < 0 || n > 80;
  };
  if (bad(settings?.letterheadGapMm)) return 'Letterhead gap must be between 0 and 80 mm';
  if (bad(settings?.footerGapMm)) return 'Footer gap must be between 0 and 80 mm';
  return '';
}

/**
 * Live preview for Print Settings — POSTs draft form values, refreshes on change.
 */
const PrintSettingsPreviewDialog = ({
  open,
  onClose,
  reportType = 'opd_bill',
  reportLabel = 'OPD Bill',
  draftSettings,
  blankRxSections = null,
}) => {
  const problem = gapProblem(draftSettings);

  const draft = useMemo(() => {
    if (!open || !draftSettings || problem) return null;
    return JSON.stringify({
      report_type: reportType,
      include_header_on_pdfs: draftSettings.includeHeaderOnPdfs,
      include_footer_on_pdfs: draftSettings.includeFooterOnPdfs !== false,
      detailed_billing_on_pdfs: draftSettings.detailedBillingOnPdfs !== false,
      prescription_include_vitals: draftSettings.prescriptionIncludeVitals !== false,
      prescription_vitals_layout: draftSettings.prescriptionVitalsLayout || 'show',
      prescription_vitals_position: draftSettings.prescriptionVitalsPosition || 'left',
      prescription_vitals_column_width_in:
        draftSettings.prescriptionVitalsColumnWidthIn != null
          ? Number(draftSettings.prescriptionVitalsColumnWidthIn)
          : 1.75,
      prescription_vital_fields: draftSettings.prescriptionVitalFields || [],
      letterhead_gap_mm: parseFloat(draftSettings.letterheadGapMm),
      footer_gap_mm: parseFloat(draftSettings.footerGapMm ?? 0),
      report_header_overrides: draftSettings.overrides || {},
      report_footer_overrides: draftSettings.footerOverrides || {},
      pdf_layout: draftSettings.pdfLayout || null,
      blank_rx_sections: blankRxSections,
      bill_paper: draftSettings.billPaper || null,
    });
  }, [open, reportType, draftSettings, blankRxSections, problem]);

  // Wait for typing to pause before asking for a new PDF.
  const [settled, setSettled] = useState(null);
  useEffect(() => {
    const timer = setTimeout(() => setSettled(draft), settled === null ? 0 : REFRESH_DELAY_MS);
    return () => clearTimeout(timer);
  }, [draft, settled]);

  const headerOn = draftSettings?.resolveIncludeHeader?.(reportType)
    ?? draftSettings?.includeHeaderOnPdfs;
  const footerOn = draftSettings?.resolveIncludeFooter?.(reportType)
    ?? draftSettings?.includeFooterOnPdfs;

  return (
    <Dialog open={open} onOpenChange={(v) => { if (!v) onClose?.(); }}>
      <DialogContent className="max-w-4xl" formNav={false} aria-describedby={undefined}>
        <DialogHeader>
          <DialogTitle>Preview — {reportLabel}</DialogTitle>
        </DialogHeader>
        <p className="text-xs text-muted-foreground">
          Sample document with your current settings (unsaved changes included).
          Letterhead: <strong>{headerOn ? 'On' : 'Off'}</strong>
          {!headerOn && (
            <> · Top gap: <strong>{draftSettings?.letterheadGapMm} mm</strong></>
          )}
          {(parseFloat(draftSettings?.footerGapMm) || 0) > 0 && (
            <> · Footer gap: <strong>{draftSettings?.footerGapMm} mm</strong></>
          )}
          {['opd_bill', 'lab_bill', 'inpatient_bill'].includes(reportType) && (
            <> · Bill summary: <strong>{draftSettings?.detailedBillingOnPdfs !== false ? 'Detailed' : 'Simple'}</strong></>
          )}
          {['opd_bill', 'lab_bill', 'lab_report'].includes(reportType) && (
            <> · Staff footer: <strong>{footerOn ? 'On' : 'Off'}</strong></>
          )}
        </p>
        {problem && <p role="alert" className="text-sm text-red-600">{problem}</p>}
        <DocumentPreview
          source={settled ? {
            path: '/api/hospital/print-settings/preview',
            method: 'post',
            body: JSON.parse(settled),
          } : null}
          fixedPaper
          filename={`${reportType}_preview.pdf`}
          onClose={onClose}
        />
      </DialogContent>
    </Dialog>
  );
};

export default PrintSettingsPreviewDialog;
