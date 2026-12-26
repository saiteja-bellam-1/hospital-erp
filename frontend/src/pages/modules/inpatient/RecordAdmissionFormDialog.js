import React, { useEffect, useMemo, useState } from 'react';
import axios from 'axios';
import { Loader2, Printer } from 'lucide-react';
import { Button } from '../../../components/ui/button';
import { Input } from '../../../components/ui/input';
import { Label } from '../../../components/ui/label';
import {
  Select, SelectContent, SelectItem, SelectTrigger, SelectValue,
} from '../../../components/ui/select';
import {
  Dialog, DialogContent, DialogFooter, DialogHeader, DialogTitle,
} from '../../../components/ui/dialog';
import PdfPreviewDialog from '../../../components/PdfPreviewDialog';
import { useToast } from '../../../hooks/use-toast';

const EMPTY = { signed_by: 'patient', guardian_name: '', guardian_relationship: '' };

/**
 * Record an Admission Form / Consent Form that was not signed during the admit
 * wizard (Operations → Docs). `form`: { type, title } or null when closed.
 */
const RecordAdmissionFormDialog = ({ form, admission, onClose, onRecorded }) => {
  const { toast } = useToast();
  const [template, setTemplate] = useState(null);
  const [docNumber, setDocNumber] = useState('');
  const [loading, setLoading] = useState(false);
  const [saving, setSaving] = useState(false);
  const [previewOpen, setPreviewOpen] = useState(false);
  const [values, setValues] = useState(EMPTY);

  const type = form?.type;
  const admissionId = admission?.id;
  const patientId = admission?.patient_id;

  useEffect(() => {
    if (!type || !admissionId || !patientId) return undefined;
    let alive = true;
    setTemplate(null);
    setDocNumber('');
    setValues(EMPTY);
    setPreviewOpen(false);
    setLoading(true);
    (async () => {
      try {
        const res = await axios.get('/api/inpatient/consent-templates', { params: { active_only: true } });
        const found = (res.data || []).find((t) => t.consent_type === type) || null;
        if (!alive) return;
        setTemplate(found);
        if (!found) return;
        // Same number as the admit wizard reserved today, if it was printed there.
        const reserved = await axios.post('/api/inpatient/consents/reserve-doc-number', {
          patient_id: String(patientId), template_id: found.id, consent_type: type,
        });
        if (alive) setDocNumber(reserved.data?.doc_number || '');
      } catch { /* a number is assigned on save when none could be reserved */ } finally {
        if (alive) setLoading(false);
      }
    })();
    return () => { alive = false; };
  }, [type, admissionId, patientId]);

  const previewParams = useMemo(() => (template ? {
    patient_id: String(patientId),
    template_id: template.id,
    admission_id: admissionId,
    ...(docNumber ? { doc_number: docNumber } : {}),
  } : {}), [template, patientId, admissionId, docNumber]);

  const byPatient = values.signed_by === 'patient';

  const save = async () => {
    const signer = byPatient ? (admission.patient_name || '') : values.guardian_name.trim();
    if (!byPatient && !signer) {
      toast({ variant: 'destructive', title: 'Name required', description: 'Enter the name of the person who signed.' });
      return;
    }
    setSaving(true);
    try {
      await axios.post(`/api/inpatient/admissions/${admissionId}/consents`, {
        consent_type: type,
        template_id: template.id,
        language: template.language || 'english',
        patient_signature: signer || 'Signed',
        patient_signature_type: 'typed',
        signed_by: values.signed_by,
        guardian_name: byPatient ? null : signer,
        guardian_relationship: byPatient ? null : (values.guardian_relationship.trim() || null),
        doc_number: docNumber || undefined,
      });
      toast({ title: `${form.title} recorded` });
      onRecorded?.();
      onClose?.();
    } catch (err) {
      toast({
        variant: 'destructive',
        title: `${form.title} not recorded`,
        description: typeof err.response?.data?.detail === 'string'
          ? err.response.data.detail : 'Please try again.',
      });
    } finally {
      setSaving(false);
    }
  };

  return (
    <>
      <Dialog open={!!form} onOpenChange={(next) => { if (!next && !saving && !previewOpen) onClose?.(); }}>
        <DialogContent className="max-w-md">
          <DialogHeader>
            <DialogTitle>Record {form?.title}</DialogTitle>
          </DialogHeader>
          {loading ? (
            <div className="flex justify-center py-8"><Loader2 className="h-6 w-6 animate-spin text-gray-400" /></div>
          ) : !template ? (
            <p className="text-sm text-red-600">
              No active template is set up for this form. Add it in Hospital Administration → Consent Templates.
            </p>
          ) : (
            <div className="space-y-4">
              <p className="text-sm text-gray-600">
                Print the form, get it signed by {admission?.patient_name || 'the patient'} or their attender, then record it here.
              </p>
              <div className="flex items-center gap-3 flex-wrap">
                <Button size="sm" variant="outline" onClick={() => setPreviewOpen(true)}>
                  <Printer className="h-4 w-4 mr-1" /> Preview / print
                </Button>
                {docNumber && <span className="text-xs text-gray-600">Doc No: <b>{docNumber}</b></span>}
              </div>
              <div>
                <Label>Signed by *</Label>
                <Select value={values.signed_by} onValueChange={(v) => setValues((p) => ({ ...p, signed_by: v }))}>
                  <SelectTrigger><SelectValue /></SelectTrigger>
                  <SelectContent>
                    <SelectItem value="patient">Patient</SelectItem>
                    <SelectItem value="guardian">Guardian / attender</SelectItem>
                    <SelectItem value="proxy">Proxy</SelectItem>
                  </SelectContent>
                </Select>
              </div>
              {!byPatient && (
                <div className="grid grid-cols-2 gap-3">
                  <div>
                    <Label>Name *</Label>
                    <Input maxLength={200} value={values.guardian_name}
                           onChange={(e) => setValues((p) => ({ ...p, guardian_name: e.target.value }))} />
                  </div>
                  <div>
                    <Label>Relationship</Label>
                    <Input maxLength={100} value={values.guardian_relationship}
                           onChange={(e) => setValues((p) => ({ ...p, guardian_relationship: e.target.value }))} />
                  </div>
                </div>
              )}
            </div>
          )}
          <DialogFooter>
            <Button variant="outline" onClick={onClose} disabled={saving}>Cancel</Button>
            {template && !loading && (
              <Button onClick={save} disabled={saving}>
                {saving && <Loader2 className="h-4 w-4 mr-1 animate-spin" />} Mark as signed
              </Button>
            )}
          </DialogFooter>
        </DialogContent>
      </Dialog>
      <PdfPreviewDialog
        open={previewOpen}
        onClose={() => setPreviewOpen(false)}
        title={form?.title || 'Form'}
        path={template ? '/api/inpatient/consents/preview-pdf' : null}
        params={previewParams}
        filename={`${(form?.title || 'form').toLowerCase().replace(/\s+/g, '-')}.pdf`}
        letterheadReportType="consent"
      />
    </>
  );
};

export default RecordAdmissionFormDialog;
