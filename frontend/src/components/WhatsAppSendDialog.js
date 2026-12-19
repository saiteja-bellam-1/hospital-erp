import React, { useEffect, useRef, useState } from 'react';
import axios from 'axios';
import { Dialog, DialogContent, DialogHeader, DialogTitle } from './ui/dialog';
import { Button } from './ui/button';
import { Input } from './ui/input';
import { Label } from './ui/label';
import { Textarea } from './ui/textarea';
import { useToast, toast as globalToast } from '../hooks/use-toast';
import { MessageCircle, Paperclip, Plus, X, FileText, Image as ImageIcon } from 'lucide-react';

const MAX_FILES = 5;
const MAX_BYTES = 15 * 1024 * 1024;
const ACCEPT = 'application/pdf,image/png,image/jpeg';

const errText = (e) => {
  const d = e?.response?.data?.detail;
  return typeof d === 'string' ? d : 'Could not send WhatsApp message';
};

// ---------------------------------------------------------------------------
// Background delivery tracker. POST /api/whatsapp/send queues the message
// (HTTP 202) and a server worker sends it. This module-level tracker polls the
// outcome and shows the result toast, so the user may close the dialog (or the
// page that opened it) and still hear whether the message went out.
// ---------------------------------------------------------------------------
const POLL_MS = 1500;
const GIVE_UP_MS = 2 * 60 * 1000;
const inFlight = new Map(); // message id -> Promise

const sleep = (ms) => new Promise((r) => { setTimeout(r, ms); });

const resultToast = (res, number) => {
  if (res.status === 'sent') {
    globalToast({
      title: 'Sent on WhatsApp',
      description: res.failover
        ? `Message delivered to ${number} from the backup number (primary unavailable)`
        : `Message delivered to ${number}`,
    });
  } else if (res.status === 'failed') {
    globalToast({ title: 'WhatsApp failed', description: res.error || 'Could not send WhatsApp message', variant: 'destructive' });
  } else {
    globalToast({
      title: 'Still sending on WhatsApp',
      description: `The message to ${number} is still being sent in the background. Check WhatsApp usage later.`,
    });
  }
};

/** Poll a queued message until sent / failed (or give up). Resolves with {status, ...}. */
export function trackWhatsAppMessage(id, number) {
  if (inFlight.has(id)) return inFlight.get(id);
  const p = (async () => {
    const deadline = Date.now() + GIVE_UP_MS;
    let res = { status: 'queued' };
    while (Date.now() < deadline) {
      await sleep(POLL_MS);
      try {
        res = (await axios.get(`/api/whatsapp/messages/${id}`)).data;
      } catch (e) {
        if (e?.response?.status === 404) { res = { status: 'failed', error: 'Message not found' }; break; }
        continue; // network blip: keep waiting
      }
      if (res.status === 'sent' || res.status === 'failed') break;
    }
    if (res.status !== 'sent' && res.status !== 'failed') res = { ...res, status: 'timeout' };
    resultToast(res, number);
    inFlight.delete(id);
    return res;
  })();
  inFlight.set(id, p);
  return p;
}

const fmtSize = (n) => (n >= 1048576 ? `${(n / 1048576).toFixed(1)} MB` : `${Math.max(1, Math.round(n / 1024))} KB`);

/**
 * Send a WhatsApp message to a patient, with removable / addable attachments.
 *
 * Props:
 *   open, onClose
 *   kind         template key (consultation_confirmation | lab_order_confirmation | lab_report |
 *                prescription | consultation_invoice | lab_invoice | pharmacy_invoice | custom)
 *   phone        prefilled number (editable)
 *   patientName, patientId, context  — template placeholders / audit
 *   getFile      optional async () => Blob  — the document PDF, attached by default but removable
 *   filename     name of that document
 */
const WhatsAppSendDialog = ({
  open, onClose, kind = 'custom', phone = '', patientName = '', patientId = null,
  context = null, getFile = null, filename = 'document.pdf',
}) => {
  const { toast } = useToast();
  const fileInput = useRef(null);
  const [number, setNumber] = useState('');
  const [message, setMessage] = useState('');
  // '' | 'uploading' (request in flight, cannot close) | 'sending' (queued on the server)
  const [phase, setPhase] = useState('');
  const sending = phase !== '';
  const mounted = useRef(true);
  const seq = useRef(0); // bumps when the dialog closes, so a late result never touches a newer send
  useEffect(() => { mounted.current = true; return () => { mounted.current = false; }; }, []);
  // { id, name, size?, file?: File, document?: true }
  const [attachments, setAttachments] = useState([]);

  useEffect(() => {
    if (!open) {
      // Closed while a queued message is still going out: the tracker keeps
      // polling and will toast the result; this dialog forgets about it.
      seq.current += 1;
      setPhase('');
      return undefined;
    }
    setNumber(phone || '');
    setAttachments(getFile ? [{ id: 'document', name: filename, document: true }] : []);
    let cancelled = false;
    axios.get('/api/whatsapp/templates/preview', { params: { kind, patient_name: patientName } })
      .then((r) => { if (!cancelled) setMessage(r.data.message || ''); })
      .catch(() => { if (!cancelled) setMessage(''); });
    return () => { cancelled = true; };
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [open, kind, phone, patientName]);

  const addFiles = (list) => {
    const incoming = Array.from(list || []);
    if (!incoming.length) return;
    setAttachments((prev) => {
      const next = [...prev];
      for (const f of incoming) {
        if (next.length >= MAX_FILES) {
          toast({ title: 'Too many attachments', description: `At most ${MAX_FILES} per message`, variant: 'destructive' });
          break;
        }
        if (!ACCEPT.split(',').includes(f.type)) {
          toast({ title: 'Unsupported file', description: `${f.name}: only PDF, PNG or JPEG`, variant: 'destructive' });
          continue;
        }
        if (f.size > MAX_BYTES) {
          toast({ title: 'File too large', description: `${f.name} is over 15 MB`, variant: 'destructive' });
          continue;
        }
        next.push({ id: `${f.name}-${f.size}-${Date.now()}-${next.length}`, name: f.name, size: f.size, file: f });
      }
      return next;
    });
    if (fileInput.current) fileInput.current.value = '';
  };

  const removeAttachment = (id) => setAttachments((prev) => prev.filter((a) => a.id !== id));

  const send = async () => {
    const my = ++seq.current;
    const current = () => mounted.current && my === seq.current;
    setPhase('uploading');
    try {
      const form = new FormData();
      form.append('phone', number);
      form.append('kind', kind);
      form.append('message', message);
      form.append('patient_name', patientName || '');
      if (patientId) form.append('patient_id', String(patientId));
      if (context) form.append('context', JSON.stringify(context));
      for (const a of attachments) {
        if (a.document) {
          const blob = await getFile();
          if (!blob) throw new Error('no-file');
          form.append('files', new File([blob], a.name, { type: blob.type || 'application/pdf' }));
        } else {
          form.append('files', a.file, a.name);
        }
      }
      const res = await axios.post('/api/whatsapp/send', form);
      const sentTo = number;
      if (res.status === 202 && res.data?.id) {
        // Queued: the server sends it in the background. The tracker shows the
        // result toast even if this dialog is closed meanwhile.
        if (current()) setPhase('sending');
        const result = await trackWhatsAppMessage(res.data.id, sentTo);
        if (!current()) return;
        setPhase('');
        if (result.status !== 'failed') onClose && onClose();
        return;
      }
      resultToast({ status: 'sent', failover: res.data?.failover }, sentTo); // older backend: sent inline
      onClose && onClose();
    } catch (e) {
      toast({ title: 'WhatsApp failed', description: e.message === 'no-file' ? 'PDF is not ready yet' : errText(e), variant: 'destructive' });
    } finally {
      if (current()) setPhase((p) => (p === 'uploading' ? '' : p));
    }
  };

  const canSend = !sending && number.trim() && (message.trim() || attachments.length > 0);

  return (
    <Dialog open={open} onOpenChange={(v) => { if (!v && phase !== 'uploading') onClose && onClose(); }}>
      <DialogContent className="max-w-lg">
        <DialogHeader>
          <DialogTitle className="flex items-center gap-2">
            <MessageCircle className="h-5 w-5 text-green-600" /> Send on WhatsApp
          </DialogTitle>
        </DialogHeader>

        <div className="space-y-4">
          <div className="space-y-1.5">
            <Label htmlFor="wa-number">
              Mobile number{patientName ? <span className="font-normal text-muted-foreground"> — {patientName}</span> : null}
            </Label>
            <Input id="wa-number" value={number} onChange={(e) => setNumber(e.target.value)} placeholder="98765 43210" />
          </div>

          <div className="space-y-1.5">
            <Label htmlFor="wa-message">Message</Label>
            <Textarea id="wa-message" rows={5} value={message} onChange={(e) => setMessage(e.target.value)} />
          </div>

          <div className="space-y-2">
            <div className="flex items-center justify-between">
              <Label className="flex items-center gap-1.5">
                <Paperclip className="h-3.5 w-3.5" /> Attachments
                <span className="font-normal text-muted-foreground">({attachments.length}/{MAX_FILES})</span>
              </Label>
              <Button
                type="button" size="sm" variant="outline" className="h-7 px-2 text-xs"
                disabled={sending || attachments.length >= MAX_FILES}
                onClick={() => fileInput.current?.click()}
              >
                <Plus className="h-3.5 w-3.5 mr-1" /> Add file
              </Button>
              <input ref={fileInput} type="file" accept={ACCEPT} multiple hidden onChange={(e) => addFiles(e.target.files)} />
            </div>

            {attachments.length === 0 ? (
              <p className="rounded-md border border-dashed px-3 py-3 text-center text-xs text-muted-foreground">
                No attachments — only the message text will be sent.
              </p>
            ) : (
              <ul className="space-y-1.5">
                {attachments.map((a) => (
                  <li key={a.id} className="flex items-center gap-2 rounded-md border bg-gray-50 px-2.5 py-1.5">
                    {/\.(png|jpe?g)$/i.test(a.name)
                      ? <ImageIcon className="h-4 w-4 shrink-0 text-gray-500" />
                      : <FileText className="h-4 w-4 shrink-0 text-red-500" />}
                    <span className="min-w-0 flex-1 truncate text-sm" title={a.name}>{a.name}</span>
                    <span className="shrink-0 text-xs text-muted-foreground">
                      {a.document ? 'Document' : fmtSize(a.size)}
                    </span>
                    <button
                      type="button" aria-label={`Remove ${a.name}`} disabled={sending}
                      className="shrink-0 rounded p-0.5 text-gray-500 hover:bg-gray-200 hover:text-red-600 disabled:opacity-50"
                      onClick={() => removeAttachment(a.id)}
                    >
                      <X className="h-4 w-4" />
                    </button>
                  </li>
                ))}
              </ul>
            )}
          </div>

          {phase === 'sending' && (
            <p className="rounded-md bg-green-50 px-3 py-2 text-xs text-green-800">
              Sending in the background… You can close this window; you will be notified when it is delivered.
            </p>
          )}
          <div className="flex gap-3 pt-1">
            <Button variant="outline" className="flex-1" onClick={onClose} disabled={phase === 'uploading'}>
              {phase === 'sending' ? 'Close' : 'Cancel'}
            </Button>
            <Button className="flex-1 bg-green-600 hover:bg-green-700" onClick={send} disabled={!canSend}>
              {sending ? 'Sending…' : 'Send'}
            </Button>
          </div>
        </div>
      </DialogContent>
    </Dialog>
  );
};

export default WhatsAppSendDialog;
