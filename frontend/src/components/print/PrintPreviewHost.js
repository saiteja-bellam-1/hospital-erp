import React from 'react';
import { Dialog, DialogContent, DialogHeader, DialogTitle } from '../ui/dialog';
import DocumentPreview from './DocumentPreview';
import { registerPrintPreviewHost } from '../../utils/printPdf';

/**
 * The one print preview behind printPdfFromUrl(). Mounted once in App.
 * Requests queue up: a checkout that prints a bill, a summary and a gate pass
 * shows them one after another instead of replacing each other.
 */
export default function PrintPreviewHost() {
  const [queue, setQueue] = React.useState([]);
  const nextId = React.useRef(0);

  React.useEffect(() => registerPrintPreviewHost((job) => {
    nextId.current += 1;
    const id = nextId.current;
    setQueue((prev) => [...prev, { ...job, id }]);
  }), []);

  const job = queue[0];
  if (!job) return null;
  const close = () => setQueue((prev) => prev.filter((j) => j.id !== job.id));
  return (
    <Dialog open onOpenChange={(open) => { if (!open) close(); }}>
      <DialogContent className="max-w-4xl" formNav={false} aria-describedby={undefined}>
        <DialogHeader>
          <DialogTitle>
            {job.title || 'Print preview'}
            {queue.length > 1 && (
              <span className="ml-2 text-sm font-normal text-muted-foreground">{queue.length - 1} more after this</span>
            )}
          </DialogTitle>
        </DialogHeader>
        <DocumentPreview
          key={job.id}
          source={job.source}
          first={job.first}
          filename={job.filename || 'document.pdf'}
          whatsapp={job.whatsapp || null}
          onClose={close}
          autoFocusPrint
        />
      </DialogContent>
    </Dialog>
  );
}
