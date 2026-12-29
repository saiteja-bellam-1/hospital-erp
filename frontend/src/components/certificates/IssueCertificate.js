import React, { useEffect, useMemo, useRef, useState } from 'react';
import axios from 'axios';
import { ArrowLeft, Eye, FileText, Loader2, Printer } from 'lucide-react';
import PatientSearchPicker from '../PatientSearchPicker';
import { Button } from '../ui/button';
import { Card, CardContent } from '../ui/card';
import { Input } from '../ui/input';
import { Label } from '../ui/label';
import { Select, SelectContent, SelectItem, SelectTrigger, SelectValue } from '../ui/select';
import { useToast } from '../../hooks/use-toast';
import { apiErrorText } from './apiErrorText';
import { localDateString } from '../../utils/localDate';
import { printPdfFromUrl } from '../../utils/printPdf';
import CertificateField from './CertificateField';

const NONE = 'none';

const defaultsFor = (type) => Object.fromEntries(
  (type?.fields || []).filter((f) => f.default !== undefined).map((f) => [f.key, f.default]),
);

/** Father or husband from the patient's emergency contact, when that is who it is. */
function guardianFrom(patient) {
  const name = (patient?.emergency_contact_name || '').trim();
  const relation = (patient?.emergency_contact_relation || '').trim().toLowerCase();
  if (!name) return null;
  if (relation === 'husband') return { relation: 'W/o', name };
  if (relation === 'father') {
    const gender = (patient.gender || '').toLowerCase();
    return { relation: { male: 'S/o', female: 'D/o' }[gender] || '', name };
  }
  return null;
}

function TypePicker({ options, onPick }) {
  const [filter, setFilter] = useState('');
  const words = filter.toLowerCase().split(/\s+/).filter(Boolean);
  const shown = options.types.filter((t) => words.every((w) => t.name.toLowerCase().includes(w)));
  return (
    <div className="space-y-5">
      <Input aria-label="Find a certificate or form" placeholder="Find a certificate or form" className="max-w-sm"
        value={filter} onChange={(e) => setFilter(e.target.value)} />
      {shown.length === 0 && <p className="text-sm text-gray-600">No form matches “{filter}”.</p>}
      {options.groups.map((group) => {
        const types = shown.filter((t) => t.group === group.key);
        return types.length > 0 && (
          <section key={group.key}>
            <h2 className="mb-2 text-sm font-semibold text-gray-700">{group.label}</h2>
            <div className="grid gap-2 sm:grid-cols-2 xl:grid-cols-3">
              {types.map((t) => (
                <button key={t.key} type="button" onClick={() => onPick(t.key)}
                  className="flex items-center gap-3 rounded-lg border bg-white px-3 py-3 text-left text-sm font-medium text-gray-900 hover:border-blue-400 hover:bg-blue-50 focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring">
                  <FileText className="h-4 w-4 shrink-0 text-blue-600" />
                  {t.name}
                </button>
              ))}
            </div>
          </section>
        );
      })}
    </div>
  );
}

/**
 * Choose a form, choose the patient, fill in what is known, print.
 * @param {object} options  from /api/certificates/options
 * @param {object|null} start  an issued certificate to copy from
 */
export default function IssueCertificate({ options, start, onIssued }) {
  const { toast } = useToast();
  const [typeKey, setTypeKey] = useState(start?.certificate_type || '');
  const type = useMemo(() => options.types.find((t) => t.key === typeKey), [options, typeKey]);
  const [patient, setPatient] = useState(start?.patient || null);
  const [doctorId, setDoctorId] = useState(() => (
    options.doctors.some((d) => d.id === start?.doctor_id) ? String(start.doctor_id) : NONE));
  const [date, setDate] = useState(localDateString());
  const [guardian, setGuardian] = useState({
    relation: start?.guardian_relation || '', name: start?.guardian_name || '',
  });
  const [values, setValues] = useState(start?.values || {});
  const [busy, setBusy] = useState('');
  const latestPatient = useRef(patient?.patient_id);

  useEffect(() => { window.scrollTo?.(0, 0); }, [typeKey]);

  const pickType = (key) => {
    setTypeKey(key);
    setValues(defaultsFor(options.types.find((t) => t.key === key)));
  };

  const pickPatient = async (next) => {
    setPatient(next);
    setGuardian({ relation: '', name: '' });
    latestPatient.current = next?.patient_id;
    if (!next) return;
    try {
      const { data } = await axios.get(`/api/patients/${next.patient_id}`);
      const found = guardianFrom(data);
      // Another patient may have been chosen, or a name typed, while this loaded.
      if (found && latestPatient.current === next.patient_id) {
        setGuardian((current) => (current.name || current.relation ? current : found));
      }
    } catch { /* only a convenience: the name can be typed */ }
  };

  const fail = (title, message) => toast({ variant: 'destructive', title, description: message });
  const payload = () => ({
    certificate_type: typeKey,
    patient_id: patient.patient_id,
    doctor_id: doctorId === NONE ? null : Number(doctorId),
    certificate_date: date || null,
    guardian_relation: guardian.relation,
    guardian_name: guardian.name,
    values,
  });

  const preview = async () => {
    setBusy('preview');
    await printPdfFromUrl('/api/certificates/preview', {
      method: 'post', body: payload(), title: `${type.name} (draft)`, filename: 'certificate-draft.pdf',
      onError: (message) => fail('Preview failed', message),
    });
    setBusy('');
  };

  const issue = async () => {
    setBusy('issue');
    let issued;
    try {
      ({ data: issued } = await axios.post('/api/certificates', payload()));
    } catch (err) {
      fail('Not issued', apiErrorText(err, 'Could not issue the certificate.'));
      setBusy('');
      return;
    }
    toast({ title: `${issued.certificate_number} issued`, description: `${issued.name} for ${issued.patient_name}` });
    await printPdfFromUrl(`/api/certificates/${issued.id}/pdf`, {
      title: `${issued.name} ${issued.certificate_number}`, filename: `${issued.certificate_number}.pdf`,
      onError: (message) => fail('Issued, but it could not be printed', `${message}. Reprint it from Issued.`),
    });
    setBusy('');
    onIssued();
  };

  if (!type) return <TypePicker options={options} onPick={pickType} />;

  return (
    <form className="max-w-4xl space-y-4" onSubmit={(e) => { e.preventDefault(); if (patient && !busy) issue(); }}>
      <div className="flex flex-wrap items-center gap-3">
        <Button type="button" variant="outline" size="sm" onClick={() => setTypeKey('')}>
          <ArrowLeft className="mr-1 h-4 w-4" /> All forms
        </Button>
        <h2 className="text-lg font-semibold text-gray-900">{type.name}</h2>
      </div>
      {type.note && <p className="text-sm text-gray-600">{type.note}</p>}

      <Card>
        <CardContent className="grid gap-4 pt-5 sm:grid-cols-2">
          <PatientSearchPicker value={patient} onChange={pickPatient} label="Patient" required className="sm:col-span-2" />
          <div>
            <Label htmlFor="cert_guardian">Father / husband / guardian</Label>
            <div className="mt-1 flex gap-2">
              <Select value={guardian.relation || NONE}
                onValueChange={(v) => setGuardian({ ...guardian, relation: v === NONE ? '' : v })}>
                <SelectTrigger className="h-9 w-24 shrink-0" aria-label="Relation"><SelectValue /></SelectTrigger>
                <SelectContent>
                  <SelectItem value={NONE}>—</SelectItem>
                  {options.relations.map((r) => <SelectItem key={r} value={r}>{r}</SelectItem>)}
                </SelectContent>
              </Select>
              <Input id="cert_guardian" className="h-9" maxLength={150} value={guardian.name}
                onChange={(e) => setGuardian({ ...guardian, name: e.target.value })} />
            </div>
          </div>
          <div>
            <Label htmlFor="cert_doctor">Doctor</Label>
            <Select value={doctorId} onValueChange={setDoctorId}>
              <SelectTrigger id="cert_doctor" className="mt-1 h-9"><SelectValue /></SelectTrigger>
              <SelectContent>
                <SelectItem value={NONE}>Leave blank</SelectItem>
                {options.doctors.map((d) => (
                  <SelectItem key={d.id} value={String(d.id)}>
                    {d.name}{d.specialization ? ` (${d.specialization})` : ''}
                  </SelectItem>
                ))}
              </SelectContent>
            </Select>
          </div>
          <div>
            <Label htmlFor="cert_date">Date on the form</Label>
            <Input id="cert_date" type="date" className="mt-1 h-9 w-44" max={localDateString()} value={date}
              onChange={(e) => setDate(e.target.value)} />
          </div>
        </CardContent>
      </Card>

      <Card>
        <CardContent className="pt-5">
          <p className="mb-4 text-sm text-gray-600">
            Fill in what you know. Anything left empty prints as a blank to complete by hand.
          </p>
          <div className="grid gap-4 sm:grid-cols-2">
            {type.fields.map((field) => (
              <CertificateField key={field.key} field={field} value={values[field.key]}
                onChange={(v) => setValues((current) => ({ ...current, [field.key]: v }))} />
            ))}
          </div>
        </CardContent>
      </Card>

      <div className="flex flex-wrap items-center gap-2">
        <Button type="submit" disabled={!patient || Boolean(busy)}>
          {busy === 'issue' ? <Loader2 className="mr-2 h-4 w-4 animate-spin" /> : <Printer className="mr-2 h-4 w-4" />}
          Issue and print
        </Button>
        <Button type="button" variant="outline" disabled={!patient || Boolean(busy)} onClick={preview}>
          {busy === 'preview' ? <Loader2 className="mr-2 h-4 w-4 animate-spin" /> : <Eye className="mr-2 h-4 w-4" />}
          Preview draft
        </Button>
        {!patient && <span className="text-sm text-gray-600">Choose the patient first.</span>}
      </div>
    </form>
  );
}
