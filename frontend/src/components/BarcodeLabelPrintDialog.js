import React from 'react';
import { Dialog, DialogContent, DialogHeader, DialogTitle } from './ui/dialog';
import LabelPrintPanel from './labels/LabelPrintPanel';

/**
 * Print one label, or a batch when `bulkBody` is given (POSTed to `path`).
 * labelKind: pharmacy | lab | patient_file — which saved sticker size to start from.
 */
export default function BarcodeLabelPrintDialog({
  open,
  onClose,
  title = 'Print barcode label',
  path,
  params,
  filename = 'label.pdf',
  bulkBody = null,
  labelKind = 'pharmacy',
}) {
  return (
    <Dialog open={open} onOpenChange={(v) => !v && onClose?.()}>
      <DialogContent className="max-w-3xl" formNav={false} aria-describedby={undefined}>
        <DialogHeader>
          <DialogTitle>{title}</DialogTitle>
        </DialogHeader>
        <LabelPrintPanel
          path={path}
          params={params}
          body={bulkBody}
          labelKind={labelKind}
          filename={filename}
          onClose={onClose}
        />
      </DialogContent>
    </Dialog>
  );
}
