import React, { useState, useEffect, useCallback, useMemo } from 'react';
import axios from 'axios';
import {
  Dialog, DialogContent, DialogHeader, DialogTitle
} from '../../../components/ui/dialog';
import { Button } from '../../../components/ui/button';
import { Input } from '../../../components/ui/input';
import { Label } from '../../../components/ui/label';
import { Textarea } from '../../../components/ui/textarea';
import { Badge } from '../../../components/ui/badge';
import {
  Select, SelectContent, SelectItem, SelectTrigger, SelectValue
} from '../../../components/ui/select';
import { useToast } from '../../../hooks/use-toast';
import PatientSearchPicker from '../../../components/PatientSearchPicker';
import PdfPreviewDialog from '../../../components/PdfPreviewDialog';
import { printPdfFromUrl } from '../../../utils/printPdf';
import {
  resolveIncludeHeaderForReport,
  usePdfPrintSettings,
} from '../../../hooks/usePdfPrintSettings';
import CaseSheetClinicalFields, {
  EMPTY_CASE_SHEET, missingCaseSheetFields,
} from './CaseSheetClinicalFields';
import {
  Search, ChevronLeft, ChevronRight, Loader2,
  Banknote, Shield, FileCheck2, Landmark,
  CheckCircle2, AlertTriangle, FileText, X, Printer, Download
} from 'lucide-react';

// Unsaved new admission, restored by "Admit Patient". Once the admission exists
// on the server it belongs to the Drafts tab: its unsaved entries are kept per
// admission for this browser tab and only restored when that draft is resumed.
const DRAFT_KEY = 'kt_admit_wizard_draft_v3';
const resumeKey = (admissionId) => `kt_admit_wizard_resume_${admissionId}`;

const persistDraft = (draft) => {
  try {
    if (draft.admission_id) {
      sessionStorage.setItem(resumeKey(draft.admission_id), JSON.stringify(draft));
    } else if (draft.patient_id) {
      localStorage.setItem(DRAFT_KEY, JSON.stringify(draft));
    }
  } catch { /* storage unavailable: the draft is just not remembered */ }
};

const readResumeEntries = (admissionId) => {
  try { return JSON.parse(sessionStorage.getItem(resumeKey(admissionId))) || null; } catch { return null; }
};

const clearResumeEntries = (admissionId) => {
  try { sessionStorage.removeItem(resumeKey(admissionId)); } catch { /* ignore */ }
};

const clearNewDraft = () => {
  try { localStorage.removeItem(DRAFT_KEY); } catch { /* ignore */ }
};

const localDateTimeValue = (d = new Date()) => {
  const pad = (n) => String(n).padStart(2, '0');
  return `${d.getFullYear()}-${pad(d.getMonth() + 1)}-${pad(d.getDate())}T${pad(d.getHours())}:${pad(d.getMinutes())}`;
};

const fromApiDateTime = (iso) => {
  if (!iso) return '';
  const d = new Date(iso);
  if (Number.isNaN(d.getTime())) return '';
  return localDateTimeValue(d);
};

const formatDraftWhen = (value) => {
  if (!value) return '—';
  const d = new Date(value);
  if (Number.isNaN(d.getTime())) return value;
  return d.toLocaleString();
};

const isFutureDateTime = (value) => {
  if (!value) return false;
  const d = new Date(value);
  if (Number.isNaN(d.getTime())) return false;
  return d.getTime() > Date.now() + 5 * 60 * 1000;
};

const SCHEME_ICONS = {
  cash:              Banknote,
  private_insurance: Shield,
  tpa:               FileCheck2,
  govt_scheme:       Landmark,
};

const EMPTY_DRAFT = {
  // Step 1
  patient_id: '',
  patient_label: '',
  room_id: '',
  bed_id: '',
  admission_type: 'elective',
  admission_date: '',
  triage_level: '',
  estimated_stay_days: '',
  admission_reason: '',
  // Person admitting / accompanying the patient (face sheet)
  admitting_person_name: '',
  admitting_person_relationship: '',
  admitting_person_address: '',
  admitting_person_phone: '',
  admitting_person_id_proof: '',
  // Step 2 — doctors
  referring_doctor_id: '',
  referring_doctor_kind: 'internal',     // 'internal' | 'external'
  referring_external_name: '',
  admitting_doctor_id: '',
  attending_physician_id: '',
  require_acceptance: false,
  // Step 2 — payer
  payer_scheme_id: '',
  scheme_member_id: '',
  scheme_approval_status: 'none',
  scheme_approval_ref: '',
  scheme_approval_amount: '',
  // Step 2 — deposit
  deposit_amount: '',
  deposit_received_at: '',
  deposit_method: 'cash',
  deposit_reference: '',
  deposit_waived: false,
  deposit_waiver_reason: '',
  // Step 4 — clinical case sheet (after activate)
  ...EMPTY_CASE_SHEET,
  // Step 5 — declarations (after admission exists)
  admission_id: '',
  admission_number: '',
  activated: false,
  // Reception clicked "Hand off to doctor / nurse": case sheet is filled after admission.
  case_sheet_handoff: false,
  face_sheet_signed: false,
  case_sheet_signed: false,
  case_sheet_printed: false,
  face_sheet_doc_number: '',
  case_sheet_doc_number: '',
  deposit_id: '',
  face_consent_id: '',
  case_consent_id: '',
};

const TOTAL_STEPS = 6;

const Stepper = ({ step }) => {
  const labels = [
    'Identity & Bed',
    'Doctors · Payer · Deposit',
    'Admit & Deposit',
    'Case Sheet',
    'Declarations',
    'Documents',
  ];
  return (
    <div className="flex flex-wrap items-center gap-x-3 gap-y-2 text-xs">
      {labels.map((label, i) => {
        const active = i + 1 === step;
        const done = i + 1 < step;
        return (
          <React.Fragment key={label}>
            <div className="flex items-center gap-1.5">
              <span className={
                'h-6 w-6 rounded-full flex items-center justify-center text-[10px] font-semibold ' +
                (done ? 'bg-green-600 text-white' :
                 active ? 'bg-blue-600 text-white' :
                 'bg-gray-200 text-gray-600')
              }>
                {done ? '✓' : i + 1}
              </span>
              <span className={active ? 'font-semibold text-blue-700' :
                                  done ? 'text-green-700' : 'text-gray-500'}>
                {label}
              </span>
            </div>
            {i < labels.length - 1 && <span className="text-gray-300">›</span>}
          </React.Fragment>
        );
      })}
    </div>
  );
};


const PayerCard = ({ scheme, selected, onSelect }) => {
  const Icon = SCHEME_ICONS[scheme.scheme_type] || Banknote;
  return (
    <button
      type="button"
      onClick={() => onSelect(scheme)}
      className={
        'border-2 rounded-lg p-3 text-left transition flex flex-col items-start gap-1 min-h-[72px] ' +
        (selected
          ? 'border-blue-500 bg-blue-50'
          : 'border-gray-200 hover:border-gray-400 bg-white')
      }
    >
      <Icon className={'h-5 w-5 ' + (selected ? 'text-blue-600' : 'text-gray-500')} />
      <span className={'text-sm font-medium ' + (selected ? 'text-blue-700' : 'text-gray-800')}>
        {scheme.name}
      </span>
      <span className="text-[10px] uppercase tracking-wide text-gray-400">
        {scheme.scheme_type.replace('_', ' ')}
      </span>
    </button>
  );
};


const freshDraft = (extra = {}) => {
  const now = localDateTimeValue();
  const draft = {
    ...EMPTY_DRAFT,
    admission_date: now,
    deposit_received_at: now,
    ...extra,
  };
  if (!draft.admission_date) draft.admission_date = now;
  if (!draft.deposit_received_at) draft.deposit_received_at = now;
  return draft;
};

const admissionToDraft = (adm) => ({
  patient_id: String(adm.patient_id || ''),
  patient_label: adm.patient_name || '',
  room_id: adm.room_id ? String(adm.room_id) : '',
  bed_id: adm.bed_id ? String(adm.bed_id) : '',
  admission_type: adm.admission_type || 'elective',
  admission_date: fromApiDateTime(adm.admission_date),
  triage_level: adm.triage_level ? String(adm.triage_level) : '',
  estimated_stay_days: adm.estimated_stay_days ? String(adm.estimated_stay_days) : '',
  admission_reason: adm.admission_reason || '',
  admitting_person_name: adm.admitting_person_name || '',
  admitting_person_relationship: adm.admitting_person_relationship || '',
  admitting_person_address: adm.admitting_person_address || '',
  admitting_person_phone: adm.admitting_person_phone || '',
  admitting_person_id_proof: adm.admitting_person_id_proof || '',
  referring_doctor_id: adm.referring_doctor_id ? String(adm.referring_doctor_id) : '',
  referring_doctor_kind: adm.referring_external_name ? 'external' : 'internal',
  referring_external_name: adm.referring_external_name || '',
  admitting_doctor_id: adm.admitting_doctor_id ? String(adm.admitting_doctor_id) : '',
  attending_physician_id: adm.attending_physician_id ? String(adm.attending_physician_id) : '',
  require_acceptance: adm.acceptance_status === 'pending',
  payer_scheme_id: adm.payer_scheme_id ? String(adm.payer_scheme_id) : '',
  scheme_member_id: adm.scheme_member_id || '',
  scheme_approval_status: adm.scheme_approval_status || 'none',
  scheme_approval_ref: adm.scheme_approval_ref || '',
  scheme_approval_amount: adm.scheme_approval_amount != null
    ? String(adm.scheme_approval_amount) : '',
  deposit_waived: !!adm.deposit_waived,
  deposit_waiver_reason: adm.deposit_waiver_reason || '',
  admission_id: String(adm.id),
  admission_number: adm.admission_number || '',
  activated: !!(adm.bed_id || adm.bed_number || adm.bed_label),
  case_sheet_handoff: false,
  face_sheet_signed: false,
  case_sheet_signed: false,
  case_sheet_printed: false,
  face_sheet_doc_number: '',
  case_sheet_doc_number: '',
});

const AdmitPatientWizard = ({
  open,
  onClose,
  onCreated,
  onDraftSaved,
  resumeAdmissionId = null,
  initialPatient = null,
  doctorsList = [],
}) => {
  const { toast } = useToast();
  const [step, setStep] = useState(1);
  const [draft, setDraft] = useState(() => freshDraft());
  const [saving, setSaving] = useState(false);

  // lookups
  const [rooms, setRooms] = useState([]);
  const [bedsInRoom, setBedsInRoom] = useState([]);
  const [schemes, setSchemes] = useState([]);
  const [templates, setTemplates] = useState([]);  // consent templates (face/case sheet)
  const [selectedPatient, setSelectedPatient] = useState(null);

  const patientFromDraftLabel = (saved) => {
    if (!saved?.patient_id) return null;
    const namePart = (saved.patient_label || '').split(' · ')[0] || '';
    const parts = namePart.trim().split(/\s+/).filter(Boolean);
    return {
      id: saved.patient_id,
      first_name: parts[0] || 'Patient',
      last_name: parts.slice(1).join(' '),
      patient_id: saved.patient_id,
      primary_phone: '',
    };
  };

  const applyInitialPatient = (p) => {
    if (!p?.id) return false;
    setSelectedPatient(p);
    setDraft(freshDraft({
      patient_id: String(p.id),
      patient_label: `${p.first_name || ''} ${p.last_name || ''}`.trim()
        + ` · ${p.gender || '—'} · MRN ${p.mrn || p.patient_id || ''}`,
    }));
    setStep(1);
    return true;
  };

  // restore draft on open (server resume takes priority over browser draft)
  useEffect(() => {
    if (!open) return;

    const loadServerDraft = async (admissionId) => {
      try {
        const res = await axios.get(`/api/inpatient/admissions/${admissionId}`);
        const adm = res.data;
        if (adm.status !== 'draft') {
          clearResumeEntries(admissionId);
          toast({
            variant: 'destructive',
            title: 'Not a draft',
            description: 'This admission is no longer in draft status.',
          });
          setDraft(freshDraft());
          setSelectedPatient(null);
          setStep(1);
          return;
        }
        const merged = freshDraft({
          ...admissionToDraft(adm),
          deposit_received_at: localDateTimeValue(),
        });
        // Case sheet / declaration entries typed before the wizard was closed.
        const entries = merged.activated ? readResumeEntries(admissionId) : null;
        if (entries) {
          [
            ...Object.keys(EMPTY_CASE_SHEET), 'case_sheet_handoff', 'face_sheet_signed',
            'case_sheet_signed', 'case_sheet_printed', 'deposit_id',
          ].forEach((key) => { if (entries[key]) merged[key] = entries[key]; });
        }
        setDraft(merged);
        setSelectedPatient({
          id: adm.patient_id,
          first_name: (adm.patient_name || 'Patient').split(' ')[0] || 'Patient',
          last_name: (adm.patient_name || '').split(' ').slice(1).join(' '),
          patient_id: adm.patient_id,
          primary_phone: '',
        });
        if (merged.activated) setStep(merged.case_sheet_handoff ? 5 : 4); // Declarations / Case Sheet
        else if (merged.admitting_doctor_id) setStep(3);
        else if (merged.room_id) setStep(2);
        else setStep(1);
      } catch {
        toast({
          variant: 'destructive',
          title: 'Could not load draft',
          description: 'The admission draft may have been cancelled or completed.',
        });
        setDraft(freshDraft());
        setSelectedPatient(null);
        setStep(1);
      }
    };

    if (resumeAdmissionId) {
      loadServerDraft(resumeAdmissionId);
      return;
    }

    // Prefill from EHR / patient chart "Admit" action — skip stale local draft
    if (applyInitialPatient(initialPatient)) {
      return;
    }

    try {
      const raw = localStorage.getItem(DRAFT_KEY);
      if (raw) {
        const saved = JSON.parse(raw);
        if (saved.admission_id) {
          // Left by an older version: already on the server (Drafts tab, or admitted).
          clearNewDraft();
          setDraft(freshDraft());
          setSelectedPatient(null);
        } else {
          setDraft(freshDraft(saved));
          setSelectedPatient(patientFromDraftLabel(saved));
        }
        setStep(1);
      } else {
        setDraft(freshDraft());
        setSelectedPatient(null);
        setStep(1);
      }
    } catch {
      setDraft(freshDraft());
      setSelectedPatient(null);
      setStep(1);
    }
  }, [open, resumeAdmissionId, initialPatient, toast]);

  // Forget the previous patient on close, so it cannot show up in (or be saved
  // back by) the next opening.
  useEffect(() => {
    if (open) return;
    setDraft(freshDraft());
    setSelectedPatient(null);
    setStep(1);
  }, [open]);

  // persist draft as user edits (step 6: already admitted, nothing to resume)
  useEffect(() => {
    if (!open || step === 6) return;
    persistDraft(draft);
  }, [draft, open, step]);

  // load rooms + schemes + consent templates once when dialog opens
  useEffect(() => {
    if (!open) return;
    axios.get('/api/inpatient/rooms', { params: { available_only: true } })
      .then(r => setRooms(r.data || [])).catch(() => setRooms([]));
    axios.get('/api/inpatient/payer-schemes', { params: { active_only: true } })
      .then(r => setSchemes(r.data || [])).catch(() => setSchemes([]));
    axios.get('/api/inpatient/consent-templates')
      .then(r => setTemplates(r.data || []))
      .catch(() => setTemplates([]));
  }, [open]);

  // load beds when room changes
  useEffect(() => {
    if (!draft.room_id) { setBedsInRoom([]); return; }
    axios.get(`/api/inpatient/rooms/${draft.room_id}/beds`)
      .then(r => setBedsInRoom((r.data || []).filter(b => b.status === 'available')))
      .catch(() => setBedsInRoom([]));
  }, [draft.room_id]);

  const selectedScheme = useMemo(
    () => schemes.find(s => s.id === parseInt(draft.payer_scheme_id, 10)) || null,
    [schemes, draft.payer_scheme_id]
  );
  const selectedRoom = useMemo(
    () => rooms.find(r => r.id === parseInt(draft.room_id, 10)) || null,
    [rooms, draft.room_id]
  );

  const faceTpl = useMemo(() => templates.find(t => t.consent_type === 'face_sheet'), [templates]);
  const caseTpl = useMemo(() => templates.find(t => t.consent_type === 'case_sheet_declaration'), [templates]);

  // Pre-reserve doc numbers on the declarations step (after admission exists).
  useEffect(() => {
    if (step !== 5 || !draft.patient_id) return;
    const reserve = async (tpl, draftKey) => {
      if (!tpl || draft[draftKey]) return;
      try {
        const res = await axios.post('/api/inpatient/consents/reserve-doc-number', {
          patient_id: String(draft.patient_id),
          template_id: tpl.id,
          consent_type: tpl.consent_type,
        });
        const num = res.data?.doc_number;
        if (num) update({ [draftKey]: num });
      } catch (_) { /* non-fatal — staff can still admit; number assigned at sign-time */ }
    };
    reserve(faceTpl, 'face_sheet_doc_number');
    reserve(caseTpl, 'case_sheet_doc_number');
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [step, draft.patient_id, faceTpl, caseTpl]);

  // Load / prefill clinical case sheet when entering step 4
  useEffect(() => {
    if (step !== 4 || !draft.admission_id) return;
    let cancelled = false;
    const load = async () => {
      try {
        const res = await axios.get(
          `/api/inpatient/admissions/${draft.admission_id}/admission-case-sheet`,
        );
        if (cancelled) return;
        const data = res.data || {};
        update({
          chief_complaint: data.chief_complaint
            || draft.chief_complaint
            || draft.admission_reason
            || '',
          present_medical_history: data.present_medical_history || draft.present_medical_history || '',
          past_history: data.past_history || draft.past_history || '',
          family_history: data.family_history || draft.family_history || '',
          provisional_diagnosis: data.provisional_diagnosis || draft.provisional_diagnosis || '',
          physical_examination_notes:
            data.physical_examination_notes || draft.physical_examination_notes || '',
          findings_at_admission: data.findings_at_admission || draft.findings_at_admission || '',
        });
      } catch {
        if (cancelled) return;
        // Prefill chief complaint from admission reason if nothing saved yet
        if (!draft.chief_complaint && draft.admission_reason) {
          update({ chief_complaint: draft.admission_reason });
        }
      }
    };
    load();
    return () => { cancelled = true; };
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [step, draft.admission_id]);

  const update = (patch) => setDraft(p => ({ ...p, ...patch }));

  const validateStep1 = () => {
    if (!draft.patient_id) return 'Select a patient.';
    if (!draft.room_id) return 'Select a ward / room.';
    if (!draft.admission_date) return 'Select the date of admission.';
    if (isFutureDateTime(draft.admission_date)) return 'Date of admission cannot be in the future.';
    if (!draft.admission_type) return 'Choose admission type.';
    if (draft.admission_type === 'emergency' && !draft.triage_level) {
      return 'Triage level is required for emergency admissions.';
    }
    if (!draft.admitting_person_name?.trim()) {
      return 'Enter the name of the person admitting / accompanying the patient.';
    }
    if (!draft.admitting_person_relationship?.trim()) {
      return 'Enter the relationship of the admitting person to the patient.';
    }
    return null;
  };
  const validateStep2 = () => {
    if (!draft.admitting_doctor_id) return 'Pick the admitting / joining doctor.';
    if (draft.referring_doctor_kind === 'internal' && !draft.referring_doctor_id
        && draft.referring_external_name === '') {
      // referring is optional altogether — only validate if they tried to fill
    }
    if (draft.referring_doctor_kind === 'external' && !draft.referring_external_name.trim()) {
      return 'Enter the external referring doctor name.';
    }
    if (!draft.payer_scheme_id) return 'Choose a payer scheme.';
    if (selectedScheme && selectedScheme.scheme_type !== 'cash' && !draft.scheme_member_id.trim()) {
      return 'Member / policy ID is required for non-cash schemes.';
    }
    if (draft.deposit_waived && !draft.deposit_waiver_reason.trim()) {
      return 'Waiver reason is required when deposit is waived.';
    }
    if (!draft.deposit_waived && (!draft.deposit_amount || parseFloat(draft.deposit_amount) <= 0)) {
      return 'Enter an advance deposit (or check Waive deposit).';
    }
    if (!draft.deposit_waived && !draft.deposit_received_at) {
      return 'Select the day the deposit was received.';
    }
    if (!draft.deposit_waived && isFutureDateTime(draft.deposit_received_at)) {
      return 'Deposit date cannot be in the future.';
    }
    return null;
  };
  const validateDeclarations = () => {
    if (!draft.face_sheet_signed) return 'Admission Form must be marked signed.';
    if (!draft.case_sheet_signed) return 'Consent Form must be marked signed.';
    if (!draft.case_sheet_handoff && !draft.case_sheet_printed) return 'Case Sheet must be marked printed.';
    return null;
  };

  const buildAdmissionPayload = () => ({
    patient_id: parseInt(draft.patient_id, 10),
    admitting_doctor_id: parseInt(draft.admitting_doctor_id, 10),
    attending_physician_id: draft.attending_physician_id
      ? parseInt(draft.attending_physician_id, 10) : null,
    room_id: parseInt(draft.room_id, 10),
    bed_id: draft.bed_id ? parseInt(draft.bed_id, 10) : null,
    admission_type: draft.admission_type,
    admission_date: draft.admission_date || null,
    admission_reason: draft.admission_reason || null,
    estimated_stay_days: draft.estimated_stay_days
      ? parseInt(draft.estimated_stay_days, 10) : null,
    triage_level: draft.admission_type === 'emergency' && draft.triage_level
      ? parseInt(draft.triage_level, 10) : null,
    referring_doctor_id: draft.referring_doctor_kind === 'internal' && draft.referring_doctor_id
      ? parseInt(draft.referring_doctor_id, 10) : null,
    referring_external_name: draft.referring_doctor_kind === 'external'
      ? (draft.referring_external_name.trim() || null) : null,
    payer_scheme_id: parseInt(draft.payer_scheme_id, 10),
    scheme_member_id: draft.scheme_member_id || null,
    scheme_approval_status: draft.scheme_approval_status || 'none',
    scheme_approval_ref: draft.scheme_approval_ref || null,
    scheme_approval_amount: draft.scheme_approval_amount
      ? parseFloat(draft.scheme_approval_amount) : null,
    require_acceptance: !!draft.require_acceptance,
    deposit_waived: !!draft.deposit_waived,
    deposit_waiver_reason: draft.deposit_waived ? draft.deposit_waiver_reason : null,
    admitting_person_name: draft.admitting_person_name?.trim() || null,
    admitting_person_relationship: draft.admitting_person_relationship?.trim() || null,
    admitting_person_address: draft.admitting_person_address?.trim() || null,
    admitting_person_phone: draft.admitting_person_phone?.trim() || null,
    admitting_person_id_proof: draft.admitting_person_id_proof?.trim() || null,
  });

  const goNext = () => {
    const err = step === 1 ? validateStep1() : step === 2 ? validateStep2() : null;
    if (err) { toast({ variant: 'destructive', title: 'Check fields', description: err }); return; }
    setStep(s => s + 1);
  };
  const goBack = () => {
    if (step === 5 && draft.admission_id) {
      setStep(4);
      return;
    }
    if (step === 4 && draft.admission_id) {
      setStep(3);
      return;
    }
    if (step === 3 && draft.admission_id && draft.activated) {
      toast({
        variant: 'destructive',
        title: 'Admission already created',
        description: 'Complete the case sheet and declarations, or cancel and manage the admission from the list.',
      });
      return;
    }
    setStep(s => Math.max(1, s - 1));
  };

  const closeAndClear = () => {
    if (draft.admission_id) clearResumeEntries(draft.admission_id);
    else clearNewDraft();
    if (draft.admission_id && step !== 6) onDraftSaved?.();
    onClose?.();
  };

  // X / Escape / click outside: keep the work, and say where to find it.
  const dismiss = () => {
    if (saving) return;
    if (draft.admission_id && step !== 6) {
      toast({
        title: 'Admission not completed',
        description: `${draft.admission_number || 'This admission'} is in the Drafts tab — resume it from there.`,
      });
      onDraftSaved?.();
    }
    onClose?.();
  };

  const handleSaveDraft = async () => {
    const err1 = validateStep1();
    if (err1) {
      toast({ variant: 'destructive', title: 'Check fields', description: err1 });
      return;
    }
    if (!draft.admitting_doctor_id) {
      persistDraft(draft);
      toast({
        title: 'Draft saved locally',
        description: 'Complete Doctors & Payer to save to the server drafts list.',
      });
      onClose?.();
      return;
    }
    const err2 = validateStep2();
    if (err2) {
      toast({ variant: 'destructive', title: 'Check fields', description: err2 });
      return;
    }

    setSaving(true);
    try {
      const payload = buildAdmissionPayload();
      let adm;
      if (draft.admission_id) {
        const res = await axios.put(
          `/api/inpatient/admissions/${draft.admission_id}/draft`,
          payload,
        );
        adm = res.data;
      } else {
        const res = await axios.post('/api/inpatient/admissions', {
          ...payload,
          save_as_draft: true,
        });
        adm = res.data;
        update({
          admission_id: String(adm.id),
          admission_number: adm.admission_number || '',
        });
      }
      clearNewDraft();
      toast({
        title: 'Draft saved',
        description: `${adm.admission_number} — resume from the Drafts tab.`,
      });
      onDraftSaved?.();
      onClose?.();
    } catch (err) {
      const detail = err.response?.data?.detail;
      const msg = typeof detail === 'string'
        ? detail
        : (detail?.message || 'Failed to save draft');
      toast({ variant: 'destructive', title: 'Error', description: msg });
    } finally {
      setSaving(false);
    }
  };

  const createAdmission = async () => {
    if (draft.admission_id && draft.activated) {
      setStep(4);
      return;
    }
    const err = validateStep2();
    if (err) { toast({ variant: 'destructive', title: 'Check fields', description: err }); return; }
    setSaving(true);
    try {
      let admissionId = draft.admission_id ? parseInt(draft.admission_id, 10) : null;
      let admissionNumber = draft.admission_number;
      const payload = buildAdmissionPayload();

      if (!admissionId) {
        const admRes = await axios.post('/api/inpatient/admissions', {
          ...payload,
          save_as_draft: true,
        });
        admissionId = admRes.data.id;
        admissionNumber = admRes.data.admission_number || '';
        clearNewDraft();
        update({
          admission_id: String(admissionId),
          admission_number: admissionNumber,
        });
      } else {
        await axios.put(`/api/inpatient/admissions/${admissionId}/draft`, payload);
      }

      await axios.post(`/api/inpatient/admissions/${admissionId}/activate`, {
        deposit_amount: draft.deposit_waived ? 0 : parseFloat(draft.deposit_amount || 0),
        deposit_method: draft.deposit_method,
        deposit_reference: draft.deposit_reference || null,
        deposit_waived: !!draft.deposit_waived,
        deposit_received_at: draft.deposit_waived ? null : (draft.deposit_received_at || null),
      });

      let depositId = '';
      if (!draft.deposit_waived && draft.deposit_amount && parseFloat(draft.deposit_amount) > 0) {
        try {
          const depsRes = await axios.get(`/api/inpatient/admissions/${admissionId}/deposits`);
          const deps = depsRes.data || [];
          const initial = deps.find((d) => d.deposit_type === 'initial') || deps[0];
          if (initial?.id) depositId = String(initial.id);
        } catch (_) { /* receipt is offered on the documents step when the id is known */ }
      }

      update({
        activated: true,
        deposit_id: depositId,
        chief_complaint: draft.chief_complaint || draft.admission_reason || '',
      });
      toast({
        title: 'Bed assigned',
        description: `${admissionNumber} — fill the case sheet now, or hand off so a doctor / nurse can fill it after admission.`,
      });
      setStep(4);
    } catch (err) {
      const detail = err.response?.data?.detail;
      let msg = 'Failed to assign bed and deposit';
      if (typeof detail === 'string') {
        msg = detail;
      } else if (detail?.code === 'draft_exists') {
        msg = detail.message || 'A draft already exists for this patient. Resume or cancel it from the Drafts tab.';
        if (detail.admission_id) {
          clearNewDraft();
          update({
            admission_id: String(detail.admission_id),
            admission_number: detail.admission_number || draft.admission_number,
          });
        }
      } else if (detail?.message) {
        msg = detail.message;
      }
      toast({ variant: 'destructive', title: 'Error', description: msg });
    } finally {
      setSaving(false);
    }
  };

  const caseSheetPayload = () => ({
    chief_complaint: draft.chief_complaint?.trim() || null,
    present_medical_history: draft.present_medical_history?.trim() || null,
    past_history: draft.past_history?.trim() || null,
    family_history: draft.family_history?.trim() || null,
    provisional_diagnosis: draft.provisional_diagnosis?.trim() || null,
    physical_examination_notes: draft.physical_examination_notes?.trim() || null,
    findings_at_admission: draft.findings_at_admission?.trim() || null,
  });

  const hasAnyCaseSheetContent = () => {
    const p = caseSheetPayload();
    return Object.values(p).some((v) => !!v);
  };

  const validateCaseSheet = () => {
    const missing = missingCaseSheetFields(draft);
    return missing.length ? `Fill in: ${missing.join(', ')}.` : null;
  };

  // Reception leaves the case sheet to the doctor / nurse: keep whatever text
  // was entered and go on to the declarations, which are signed at the desk.
  // The case sheet is filled later from the admission's Operations → Docs tab.
  const handOffDraft = async () => {
    if (!draft.admission_id || !draft.activated) return;
    setSaving(true);
    try {
      if (hasAnyCaseSheetContent()) {
        await axios.put(
          `/api/inpatient/admissions/${parseInt(draft.admission_id, 10)}/admission-case-sheet`,
          caseSheetPayload(),
        );
      }
      update({ case_sheet_handoff: true });
      setStep(5);
    } catch (err) {
      const detail = err.response?.data?.detail;
      const msg = typeof detail === 'string'
        ? detail
        : (detail?.message || 'Failed to hand off the case sheet');
      toast({ variant: 'destructive', title: 'Error', description: msg });
    } finally {
      setSaving(false);
    }
  };

  const saveCaseSheetAndContinue = async () => {
    if (!draft.admission_id) {
      toast({ variant: 'destructive', title: 'No admission', description: 'Create the admission first.' });
      return;
    }
    const csErr = validateCaseSheet();
    if (csErr) {
      toast({ variant: 'destructive', title: 'Case sheet incomplete', description: csErr });
      return;
    }
    setSaving(true);
    try {
      await axios.put(
        `/api/inpatient/admissions/${draft.admission_id}/admission-case-sheet`,
        caseSheetPayload(),
      );
      update({ case_sheet_handoff: false });
      setStep(5);
    } catch (err) {
      const detail = err.response?.data?.detail;
      const msg = typeof detail === 'string'
        ? detail
        : (detail?.message || 'Failed to save case sheet');
      toast({ variant: 'destructive', title: 'Error', description: msg });
    } finally {
      setSaving(false);
    }
  };

  // `signLater` (hand-off only, e.g. an emergency): admit now, record the forms
  // already marked signed, and leave the rest pending in Operations → Docs.
  const finishDeclarations = async ({ signLater = false } = {}) => {
    const handoff = draft.case_sheet_handoff;
    const csErr = handoff ? null : validateCaseSheet();
    if (csErr) {
      toast({ variant: 'destructive', title: 'Case sheet incomplete', description: csErr });
      setStep(4);
      return;
    }
    const err = signLater ? null : validateDeclarations();
    if (err) { toast({ variant: 'destructive', title: 'Cannot finish', description: err }); return; }
    if (!draft.admission_id) {
      toast({ variant: 'destructive', title: 'No admission', description: 'Create the admission first.' });
      return;
    }
    if ((draft.face_sheet_signed && !faceTpl) || (draft.case_sheet_signed && !caseTpl)) {
      toast({
        variant: 'destructive',
        title: 'Templates missing',
        description: 'Admission Form / Consent Form templates are not configured. Restart the backend or add them in Hospital Administration.',
      });
      return;
    }
    setSaving(true);
    try {
      const admissionId = parseInt(draft.admission_id, 10);
      // A retry after a failed step must not record the same form twice.
      const recorded = await axios.get(
        `/api/inpatient/admissions/${admissionId}/consents`, { params: { active_only: true } },
      ).then((r) => r.data || []).catch(() => []);
      const recordConsent = async (template, reservedDocNumber, label) => {
        const existing = recorded.find((c) => c.consent_type === template.consent_type);
        if (existing) return existing;
        try {
          const res = await axios.post(`/api/inpatient/admissions/${admissionId}/consents`, {
            consent_type: template.consent_type,
            template_id: template.id,
            language: template.language || 'english',
            patient_signature: draft.patient_label || 'Signed at admission',
            patient_signature_type: 'typed',
            signed_by: 'patient',
            doc_number: reservedDocNumber || undefined,
          });
          return res.data || null;
        } catch (postErr) {
          const detail = postErr.response?.data?.detail;
          const msg = typeof detail === 'string'
            ? detail
            : (detail?.message || `Could not record ${label}`);
          throw new Error(msg);
        }
      };
      const faceConsent = draft.face_sheet_signed
        ? await recordConsent(faceTpl, draft.face_sheet_doc_number, 'admission form') : null;
      const caseConsent = draft.case_sheet_signed
        ? await recordConsent(caseTpl, draft.case_sheet_doc_number, 'consent form') : null;

      await axios.post(`/api/inpatient/admissions/${admissionId}/complete-admission`, {
        case_sheet_handoff: handoff,
      });

      clearResumeEntries(admissionId);
      update({
        face_consent_id: faceConsent?.id ? String(faceConsent.id) : '',
        case_consent_id: caseConsent?.id ? String(caseConsent.id) : '',
      });
      const pending = [
        !faceConsent && 'Admission Form', !caseConsent && 'Consent Form', handoff && 'Case Sheet',
      ].filter(Boolean);
      toast({
        title: 'Patient admitted',
        description: pending.length
          ? `Still to complete in Operations → Docs: ${pending.join(', ')}.${draft.require_acceptance ? ' Awaiting IP doctor acceptance.' : ''}`
          : draft.require_acceptance
          ? 'Awaiting IP doctor acceptance. Preview or download the documents on the next step.'
          : 'Admission complete. Preview or download the documents on the next step.',
      });
      onCreated?.({ id: admissionId, admission_number: draft.admission_number });
      setStep(6);
    } catch (err) {
      const msg = (typeof err.response?.data?.detail === 'string' ? err.response.data.detail : null)
        || err.message
        || 'Failed to record declarations';
      toast({ variant: 'destructive', title: 'Error', description: msg });
    } finally {
      setSaving(false);
    }
  };

  return (
    <Dialog open={open} onOpenChange={v => !v && dismiss()}>
      <DialogContent className="max-w-5xl max-h-[92vh] overflow-y-auto">
        <DialogHeader>
          <DialogTitle className="flex items-center justify-between">
            <span>Admit Patient</span>
            <span className="text-xs font-normal text-gray-500">Step {step} of {TOTAL_STEPS}</span>
          </DialogTitle>
        </DialogHeader>

        <div className="border-b pb-3 mb-4">
          <Stepper step={step} />
        </div>

        {/* ---------- STEP 1 ---------- */}
        {step === 1 && (
          <div className="space-y-4">
            <section>
              <PatientSearchPicker
                value={selectedPatient}
                onChange={(p) => {
                  setSelectedPatient(p);
                  if (p) {
                    update({
                      patient_id: p.id,
                      patient_label: `${p.first_name} ${p.last_name} · ${p.gender || '—'} · MRN ${p.mrn || p.patient_id}`,
                    });
                  } else {
                    update({ patient_id: '', patient_label: '' });
                  }
                }}
                label="Patient"
                required
              />
            </section>

            <section className="grid grid-cols-2 gap-3">
              <div>
                <Label>Ward / Room *</Label>
                <Select value={draft.room_id ? String(draft.room_id) : ''}
                        onValueChange={v => update({ room_id: v, bed_id: '' })}>
                  <SelectTrigger><SelectValue placeholder="Select room" /></SelectTrigger>
                  <SelectContent>
                    {rooms.map(r => (
                      <SelectItem key={r.id} value={String(r.id)}>
                        {r.room_number} · {r.room_type} · ₹{r.room_charge_per_day}/day · {r.available_beds} bed(s) free
                      </SelectItem>
                    ))}
                  </SelectContent>
                </Select>
              </div>
              <div>
                <Label>Bed</Label>
                <Select value={draft.bed_id ? String(draft.bed_id) : ''}
                        onValueChange={v => update({ bed_id: v })}
                        disabled={!draft.room_id || bedsInRoom.length === 0}>
                  <SelectTrigger>
                    <SelectValue placeholder={bedsInRoom.length ? 'Pick a bed' : 'No structured beds'} />
                  </SelectTrigger>
                  <SelectContent>
                    {bedsInRoom.map(b => (
                      <SelectItem key={b.id} value={String(b.id)}>Bed {b.bed_label}</SelectItem>
                    ))}
                  </SelectContent>
                </Select>
              </div>
            </section>

            <section className="grid grid-cols-2 gap-3">
              <div>
                <Label>Date of admission *</Label>
                <Input type="datetime-local"
                       value={draft.admission_date}
                       onChange={e => update({ admission_date: e.target.value })} />
                <p className="text-[11px] text-gray-500 mt-1">
                  Stay length and admission documents use this date.
                </p>
              </div>
              <div>
                <Label>Admission type *</Label>
                <Select value={draft.admission_type}
                        onValueChange={v => update({ admission_type: v })}>
                  <SelectTrigger><SelectValue /></SelectTrigger>
                  <SelectContent>
                    <SelectItem value="elective">Elective</SelectItem>
                    <SelectItem value="emergency">Emergency</SelectItem>
                    <SelectItem value="transfer">Transfer</SelectItem>
                  </SelectContent>
                </Select>
              </div>
              <div>
                <Label>Estimated stay (days)</Label>
                <Input type="number" min="1"
                       value={draft.estimated_stay_days}
                       onChange={e => update({ estimated_stay_days: e.target.value })}
                       placeholder="e.g. 3" />
              </div>
            </section>

            {draft.admission_type === 'emergency' && (
              <section>
                <Label>Triage level *</Label>
                <Select value={draft.triage_level}
                        onValueChange={v => update({ triage_level: v })}>
                  <SelectTrigger><SelectValue placeholder="ESI 1–5" /></SelectTrigger>
                  <SelectContent>
                    <SelectItem value="1">1 — Resuscitation</SelectItem>
                    <SelectItem value="2">2 — Emergent</SelectItem>
                    <SelectItem value="3">3 — Urgent</SelectItem>
                    <SelectItem value="4">4 — Less urgent</SelectItem>
                    <SelectItem value="5">5 — Non-urgent</SelectItem>
                  </SelectContent>
                </Select>
              </section>
            )}

            <section>
              <Label>Admission reason / chief complaint</Label>
              <Textarea rows={2}
                        value={draft.admission_reason}
                        onChange={e => update({ admission_reason: e.target.value })}
                        placeholder="e.g. Chest pain, requires cardiac evaluation" />
            </section>

            <section className="space-y-3 border rounded-lg p-3 bg-gray-50">
              <h3 className="font-semibold text-sm text-gray-700">
                Person admitting / accompanying patient *
              </h3>
              <p className="text-xs text-gray-500">
                Printed on the admission face sheet as the responsible attendant.
              </p>
              <div className="grid grid-cols-2 gap-3">
                <div>
                  <Label>Full name *</Label>
                  <Input value={draft.admitting_person_name}
                         onChange={e => update({ admitting_person_name: e.target.value })}
                         placeholder="Name of person admitting patient" />
                </div>
                <div>
                  <Label>Relationship to patient *</Label>
                  <Select value={draft.admitting_person_relationship || ''}
                          onValueChange={v => {
                            const patch = { admitting_person_relationship: v };
                            if (v === 'Self' && selectedPatient) {
                              patch.admitting_person_name =
                                `${selectedPatient.first_name} ${selectedPatient.last_name}`.trim();
                              if (selectedPatient.primary_phone) {
                                patch.admitting_person_phone = selectedPatient.primary_phone;
                              }
                            }
                            update(patch);
                          }}>
                    <SelectTrigger><SelectValue placeholder="Select relationship" /></SelectTrigger>
                    <SelectContent>
                      {['Self', 'Spouse', 'Parent', 'Child', 'Sibling', 'Friend', 'Guardian', 'Other'].map(r => (
                        <SelectItem key={r} value={r}>{r}</SelectItem>
                      ))}
                    </SelectContent>
                  </Select>
                </div>
                <div>
                  <Label>Phone</Label>
                  <Input value={draft.admitting_person_phone}
                         onChange={e => update({ admitting_person_phone: e.target.value })}
                         placeholder="Mobile number" />
                </div>
                <div>
                  <Label>ID proof (type / number)</Label>
                  <Input value={draft.admitting_person_id_proof}
                         onChange={e => update({ admitting_person_id_proof: e.target.value })}
                         placeholder="e.g. Aadhaar xxxx, Voter ID" />
                </div>
                <div className="col-span-2">
                  <Label>Address</Label>
                  <Textarea rows={2}
                            value={draft.admitting_person_address}
                            onChange={e => update({ admitting_person_address: e.target.value })}
                            placeholder="Full address of the admitting person" />
                </div>
              </div>
            </section>
          </div>
        )}

        {/* ---------- STEP 2 ---------- */}
        {step === 2 && (
          <div className="space-y-5">
            {/* Doctors */}
            <section className="space-y-3">
              <h3 className="font-semibold text-sm text-gray-700 border-b pb-1">Doctors</h3>

              <div>
                <Label>Referring doctor (optional)</Label>
                <div className="flex gap-3 mb-2">
                  <label className="flex items-center gap-1 text-sm">
                    <input type="radio" name="ref_kind"
                           checked={draft.referring_doctor_kind === 'internal'}
                           onChange={() => update({ referring_doctor_kind: 'internal',
                                                    referring_external_name: '' })} />
                    Internal
                  </label>
                  <label className="flex items-center gap-1 text-sm">
                    <input type="radio" name="ref_kind"
                           checked={draft.referring_doctor_kind === 'external'}
                           onChange={() => update({ referring_doctor_kind: 'external',
                                                    referring_doctor_id: '' })} />
                    External
                  </label>
                </div>
                {draft.referring_doctor_kind === 'internal' ? (
                  <Select value={draft.referring_doctor_id ? String(draft.referring_doctor_id) : ''}
                          onValueChange={v => update({ referring_doctor_id: v })}>
                    <SelectTrigger><SelectValue placeholder="Pick referring doctor (optional)" /></SelectTrigger>
                    <SelectContent>
                      {doctorsList.map(d => (
                        <SelectItem key={d.id} value={String(d.id)}>
                          Dr. {d.first_name} {d.last_name}
                          {d.specialization ? ` · ${d.specialization}` : ''}
                        </SelectItem>
                      ))}
                    </SelectContent>
                  </Select>
                ) : (
                  <Input value={draft.referring_external_name}
                         onChange={e => update({ referring_external_name: e.target.value })}
                         placeholder="External doctor name & clinic" />
                )}
              </div>

              <div className="grid grid-cols-2 gap-3">
                <div>
                  <Label>Admitting / joining doctor *</Label>
                  <Select value={draft.admitting_doctor_id ? String(draft.admitting_doctor_id) : ''}
                          onValueChange={v => update({ admitting_doctor_id: v })}>
                    <SelectTrigger><SelectValue placeholder="Select doctor" /></SelectTrigger>
                    <SelectContent>
                      {doctorsList.map(d => (
                        <SelectItem key={d.id} value={String(d.id)}>
                          Dr. {d.first_name} {d.last_name}
                          {d.specialization ? ` · ${d.specialization}` : ''}
                        </SelectItem>
                      ))}
                    </SelectContent>
                  </Select>
                </div>
                <div>
                  <Label>Attending physician (under whom)</Label>
                  <Select value={draft.attending_physician_id ? String(draft.attending_physician_id) : ''}
                          onValueChange={v => update({ attending_physician_id: v })}>
                    <SelectTrigger><SelectValue placeholder="Same as admitting if blank" /></SelectTrigger>
                    <SelectContent>
                      {doctorsList.map(d => (
                        <SelectItem key={d.id} value={String(d.id)}>
                          Dr. {d.first_name} {d.last_name}
                          {d.specialization ? ` · ${d.specialization}` : ''}
                        </SelectItem>
                      ))}
                    </SelectContent>
                  </Select>
                </div>
              </div>

              <label className="flex items-start gap-2 text-sm">
                <input type="checkbox"
                       className="mt-0.5"
                       checked={draft.require_acceptance}
                       onChange={e => update({ require_acceptance: e.target.checked })} />
                <span>
                  Require IP-doctor acceptance before clinical actions
                  <span className="block text-xs text-gray-500">
                    Recommended. Uncheck only if the admitting doctor will also handle the patient on the floor.
                  </span>
                </span>
              </label>
            </section>

            {/* Payer */}
            <section className="space-y-3">
              <h3 className="font-semibold text-sm text-gray-700 border-b pb-1">Payer</h3>
              {schemes.length === 0 ? (
                <div className="text-sm text-gray-500 border rounded p-3">
                  No active payer schemes. Ask an admin to add them in
                  Billing → Payer Schemes.
                </div>
              ) : (
                <div className="grid grid-cols-3 gap-2">
                  {schemes.map(s => (
                    <PayerCard
                      key={s.id}
                      scheme={s}
                      selected={parseInt(draft.payer_scheme_id, 10) === s.id}
                      onSelect={(sc) => update({ payer_scheme_id: String(sc.id) })}
                    />
                  ))}
                </div>
              )}

              {selectedScheme && selectedScheme.scheme_type !== 'cash' && (
                <div className="grid grid-cols-2 gap-3 pt-1">
                  <div>
                    <Label>Member / Policy ID *</Label>
                    <Input value={draft.scheme_member_id}
                           onChange={e => update({ scheme_member_id: e.target.value })}
                           placeholder="e.g. AGS-1029-3811" />
                  </div>
                  <div>
                    <Label>Approval status</Label>
                    <Select value={draft.scheme_approval_status}
                            onValueChange={v => update({ scheme_approval_status: v })}>
                      <SelectTrigger><SelectValue /></SelectTrigger>
                      <SelectContent>
                        <SelectItem value="none">Not submitted</SelectItem>
                        <SelectItem value="pending">Pending</SelectItem>
                        <SelectItem value="approved">Approved</SelectItem>
                        <SelectItem value="rejected">Rejected</SelectItem>
                      </SelectContent>
                    </Select>
                  </div>
                  <div>
                    <Label>Approval ref</Label>
                    <Input value={draft.scheme_approval_ref}
                           onChange={e => update({ scheme_approval_ref: e.target.value })}
                           placeholder="Approval letter no." />
                  </div>
                  <div>
                    <Label>Approved amount (₹)</Label>
                    <Input type="number" min="0" step="0.01"
                           value={draft.scheme_approval_amount}
                           onChange={e => update({ scheme_approval_amount: e.target.value })} />
                  </div>
                </div>
              )}
            </section>

            {/* Deposit */}
            <section className="space-y-3">
              <h3 className="font-semibold text-sm text-gray-700 border-b pb-1">Advance deposit</h3>
              {draft.deposit_waived ? (
                <Textarea rows={2}
                          value={draft.deposit_waiver_reason}
                          onChange={e => update({ deposit_waiver_reason: e.target.value })}
                          placeholder="Waiver reason (required) — e.g. life-threatening emergency, Supreme Court / CEA Act compliance" />
              ) : (
                <div className="grid grid-cols-3 gap-3">
                  <div>
                    <Label>Amount ₹ *</Label>
                    <Input type="number" min="0" step="0.01"
                           value={draft.deposit_amount}
                           onChange={e => update({ deposit_amount: e.target.value })} />
                  </div>
                  <div>
                    <Label>Method</Label>
                    <Select value={draft.deposit_method}
                            onValueChange={v => update({ deposit_method: v })}>
                      <SelectTrigger><SelectValue /></SelectTrigger>
                      <SelectContent>
                        <SelectItem value="cash">Cash</SelectItem>
                        <SelectItem value="card">Card</SelectItem>
                        <SelectItem value="upi">UPI</SelectItem>
                        <SelectItem value="cheque">Cheque</SelectItem>
                        <SelectItem value="online">Online transfer</SelectItem>
                      </SelectContent>
                    </Select>
                  </div>
                  <div>
                    <Label>Reference no.</Label>
                    <Input value={draft.deposit_reference}
                           onChange={e => update({ deposit_reference: e.target.value })}
                           placeholder="Optional" />
                  </div>
                  <div className="col-span-3">
                    <Label>Received on *</Label>
                    <Input type="datetime-local"
                           className="max-w-xs"
                           value={draft.deposit_received_at}
                           onChange={e => update({ deposit_received_at: e.target.value })} />
                    <p className="text-[11px] text-gray-500 mt-1">
                      The day this money was received. Later deposits use their own date.
                    </p>
                  </div>
                </div>
              )}
              <label className="flex items-center gap-2 text-sm">
                <input type="checkbox"
                       checked={draft.deposit_waived}
                       onChange={e => update({ deposit_waived: e.target.checked })} />
                Waive deposit (e.g. emergency / charity case)
              </label>
            </section>
          </div>
        )}

        {/* ---------- STEP 3 — create admission + deposit ---------- */}
        {step === 3 && (
          <div className="space-y-4">
            {draft.admission_id ? (
              <div className="rounded-lg border border-green-200 bg-green-50 p-4 space-y-2">
                <div className="flex items-center gap-2 text-green-800 font-medium">
                  <CheckCircle2 className="h-5 w-5" />
                  Admission created
                </div>
                <p className="text-sm text-green-900">
                  <span className="font-semibold">{draft.admission_number}</span>
                  {' '}for {draft.patient_label.split(' · ')[0] || 'patient'}.
                  Continue to print face sheet and case sheet with this admission number.
                </p>
              </div>
            ) : (
              <>
                <p className="text-sm text-gray-700">
                  Review the summary below, then create the admission and record the advance deposit.
                  Documents are collected at the end of the admission, after the case sheet and declarations.
                </p>
                <div className="rounded-lg border bg-gray-50 p-4 text-sm space-y-2">
                  <div><span className="text-gray-500">Patient:</span> {draft.patient_label || '—'}</div>
                  <div>
                    <span className="text-gray-500">Room / bed:</span>{' '}
                    {selectedRoom ? selectedRoom.room_number : '—'}
                    {draft.bed_id && bedsInRoom.length
                      ? ` · Bed ${bedsInRoom.find(b => String(b.id) === String(draft.bed_id))?.bed_label || ''}`
                      : ''}
                  </div>
                  <div><span className="text-gray-500">Type:</span> {draft.admission_type}</div>
                  <div>
                    <span className="text-gray-500">Date of admission:</span>{' '}
                    {formatDraftWhen(draft.admission_date)}
                  </div>
                  <div>
                    <span className="text-gray-500">Admitting person:</span>{' '}
                    {draft.admitting_person_name || '—'}
                    {draft.admitting_person_relationship
                      ? ` (${draft.admitting_person_relationship})` : ''}
                  </div>
                  <div><span className="text-gray-500">Payer:</span> {selectedScheme?.name || '—'}</div>
                  <div>
                    <span className="text-gray-500">Deposit:</span>{' '}
                    {draft.deposit_waived
                      ? `Waived — ${draft.deposit_waiver_reason || 'no reason given'}`
                      : `₹${draft.deposit_amount || '0'} (${draft.deposit_method}) on ${formatDraftWhen(draft.deposit_received_at)}`}
                  </div>
                </div>
              </>
            )}
          </div>
        )}

        {/* ---------- STEP 4 — clinical case sheet ---------- */}
        {step === 4 && (
          <div className="space-y-4">
            {draft.admission_number && (
              <div className="rounded-lg border border-blue-200 bg-blue-50 px-3 py-2 text-sm text-blue-900">
                Admission No: <span className="font-semibold">{draft.admission_number}</span>
              </div>
            )}
            <p className="text-sm text-gray-700">
              Enter clinical case sheet details (complaints, history, provisional findings).
              These carry into the discharge summary. Fields marked <span className="text-red-600">*</span> are
              required to complete the admission.
            </p>
            <div className="rounded-lg border border-amber-200 bg-amber-50 px-3 py-2 text-xs text-amber-900">
              Not filled at the desk? Use <b>Hand off to doctor / nurse</b> — you go on to the
              declarations, and a doctor or nurse fills the case sheet after admission from the
              admission&apos;s Operations → Docs tab.
            </div>
            <CaseSheetClinicalFields
              values={draft}
              onChange={update}
              markRequired
              chiefComplaintPlaceholder="Pre-filled from admission reason when available"
            />
          </div>
        )}

        {/* ---------- STEP 5 — declarations ---------- */}
        {step === 5 && (
          <div className="space-y-4">
            {draft.admission_number && (
              <div className="rounded-lg border border-blue-200 bg-blue-50 px-3 py-2 text-sm text-blue-900">
                Admission No: <span className="font-semibold">{draft.admission_number}</span>
                {' '}— printed forms will include this number.
              </div>
            )}
            <p className="text-sm text-gray-700">
              {draft.case_sheet_handoff
                ? 'Mark the Admission Form and Consent Form once they are signed. In an emergency, use Sign later to admit now and record them afterwards from Operations → Docs.'
                : 'Mark the Admission Form, Consent Form, and Case Sheet once they are signed.'}
              {' '}
              Preview is available here. Downloads are collected together after the admission is complete.
            </p>
            <div className="grid grid-cols-1 md:grid-cols-3 gap-3">
              <DeclarationCard
                title="Admission Form"
                subtitle="Patient identification + responsible person details"
                template={faceTpl}
                signed={draft.face_sheet_signed}
                onToggle={v => update({ face_sheet_signed: v })}
                docNumber={draft.face_sheet_doc_number}
                patientId={draft.patient_id}
                admissionId={draft.admission_id}
                roomId={draft.room_id}
                doctorId={draft.admitting_doctor_id}
                referringDoctorId={draft.referring_doctor_kind === 'internal' ? draft.referring_doctor_id : ''}
                admissionReason={draft.admission_reason}
              />
              <DeclarationCard
                title="Consent Form"
                subtitle="General consent for treatment"
                template={caseTpl}
                signed={draft.case_sheet_signed}
                onToggle={v => update({ case_sheet_signed: v })}
                docNumber={draft.case_sheet_doc_number}
                patientId={draft.patient_id}
                admissionId={draft.admission_id}
                roomId={draft.room_id}
                doctorId={draft.admitting_doctor_id}
                referringDoctorId={draft.referring_doctor_kind === 'internal' ? draft.referring_doctor_id : ''}
                admissionReason={draft.admission_reason}
              />
              {draft.case_sheet_handoff ? (
                <div className="border-2 border-amber-200 bg-amber-50 rounded-lg p-3">
                  <div className="flex items-start gap-2">
                    <FileText className="h-5 w-5 text-amber-700" />
                    <div className="flex-1">
                      <div className="font-medium text-sm">Case Sheet</div>
                      <div className="text-xs text-amber-900">
                        Handed off to doctor / nurse. Not needed to complete the admission.
                      </div>
                    </div>
                  </div>
                </div>
              ) : (
                <CaseSheetPrintCard
                  admissionId={draft.admission_id}
                  printed={draft.case_sheet_printed}
                  onToggle={v => update({ case_sheet_printed: v })}
                />
              )}
            </div>
            {(!faceTpl || !caseTpl) && (
              <div className="flex items-start gap-2 bg-amber-50 border border-amber-200 rounded p-3 text-sm">
                <AlertTriangle className="h-4 w-4 text-amber-600 mt-0.5" />
                <span>
                  Default Admission Form / Consent Form templates not yet seeded. Restart the backend to auto-seed
                  them, or add them manually in Hospital Administration → Consent Templates.
                </span>
              </div>
            )}
          </div>
        )}

        {step === 6 && (
          <AdmissionDocumentsStep draft={draft} />
        )}

        {/* Footer actions */}
        <div className="flex items-center justify-between pt-4 mt-4 border-t">
          <div>
            {step > 1 && step < 6 && (
              <Button variant="outline" onClick={goBack}>
                <ChevronLeft className="h-4 w-4 mr-1" /> Back
              </Button>
            )}
          </div>
          <div className="flex gap-2">
            {step < 4 && !(step === 3 && draft.activated) && (
              <Button variant="ghost" onClick={handleSaveDraft} disabled={saving}>
                Save draft
              </Button>
            )}
            {step === 4 && draft.activated && (
              <Button variant="outline" onClick={handOffDraft} disabled={saving}>
                Hand off to doctor / nurse
              </Button>
            )}
            <Button variant="ghost" onClick={closeAndClear}>{step === 6 ? 'Done' : 'Cancel'}</Button>
            {step < 3 && (
              <Button onClick={goNext}>
                Next <ChevronRight className="h-4 w-4 ml-1" />
              </Button>
            )}
            {step === 3 && (
              <Button onClick={createAdmission} disabled={saving}>
                {saving && <Loader2 className="h-4 w-4 mr-2 animate-spin" />}
                {draft.admission_id && draft.activated
                  ? 'Continue to case sheet'
                  : 'Create admission & deposit'}
              </Button>
            )}
            {step === 4 && (
              <Button onClick={saveCaseSheetAndContinue} disabled={saving}>
                {saving && <Loader2 className="h-4 w-4 mr-2 animate-spin" />}
                Save & continue
                <ChevronRight className="h-4 w-4 ml-1" />
              </Button>
            )}
            {step === 5 && draft.case_sheet_handoff
              && !(draft.face_sheet_signed && draft.case_sheet_signed) && (
              <Button variant="outline" onClick={() => finishDeclarations({ signLater: true })} disabled={saving}>
                Sign later &amp; admit
              </Button>
            )}
            {step === 5 && (
              <Button onClick={() => finishDeclarations()} disabled={saving}>
                {saving && <Loader2 className="h-4 w-4 mr-2 animate-spin" />}
                Complete admission
              </Button>
            )}
          </div>
        </div>
      </DialogContent>
    </Dialog>
  );
};


const formatInr = (n) => `₹${Number(n || 0).toLocaleString('en-IN', { maximumFractionDigits: 2 })}`;

// `deposits`: the admission's deposits loaded from the server (null while
// loading / on error — then fall back to the id captured when the bed was
// assigned). Admissions resumed from Drafts never have that id, so loading
// is what makes the receipt show for hand-offs.
const admissionDocumentList = (draft, deposits = null) => {
  const number = draft.admission_number || draft.admission_id || 'admission';
  const docs = [];
  if (Array.isArray(deposits)) {
    deposits
      .filter((d) => d.deposit_type !== 'refund')
      .sort((a, b) => new Date(a.received_at) - new Date(b.received_at) || a.id - b.id)
      .forEach((d) => {
        const kind = d.deposit_type === 'initial' ? 'Deposit receipt' : 'Top-up deposit receipt';
        docs.push({
          key: `deposit-${d.id}`,
          title: `${kind} — ${d.deposit_number} (${formatInr(d.amount)})`,
          path: `/api/inpatient/deposits/${d.id}/receipt/pdf`,
          filename: `deposit-receipt-${d.deposit_number || number}.pdf`,
          reportType: 'deposit_receipt',
        });
      });
  } else if (draft.deposit_id) {
    docs.push({
      key: 'deposit',
      title: 'Deposit receipt',
      path: `/api/inpatient/deposits/${draft.deposit_id}/receipt/pdf`,
      filename: `deposit-receipt-${number}.pdf`,
      reportType: 'deposit_receipt',
    });
  }
  if (draft.face_consent_id) {
    docs.push({
      key: 'admission-form',
      title: 'Admission form',
      path: `/api/inpatient/consents/${draft.face_consent_id}/pdf`,
      filename: `admission-form-${number}.pdf`,
      reportType: 'consent',
    });
  }
  if (draft.case_consent_id) {
    docs.push({
      key: 'consent',
      title: 'Consent form',
      path: `/api/inpatient/consents/${draft.case_consent_id}/pdf`,
      filename: `consent-form-${number}.pdf`,
      reportType: 'consent',
    });
  }
  if (draft.admission_id) {
    docs.push({
      key: 'case-sheet',
      title: 'Case sheet',
      path: `/api/inpatient/admissions/${draft.admission_id}/admission-case-sheet/pdf`,
      filename: `case-sheet-${number}.pdf`,
      reportType: 'consent',
    });
  }
  return docs;
};

const AdmissionDocumentsStep = ({ draft }) => {
  const { toast } = useToast();
  const { settings, isLoading: settingsLoading } = usePdfPrintSettings();
  const [includeHeader, setIncludeHeader] = useState(true);
  const [headerReady, setHeaderReady] = useState(false);
  const [preview, setPreview] = useState(null);
  const [downloading, setDownloading] = useState(false);
  const [deposits, setDeposits] = useState(null);
  const docs = admissionDocumentList(draft, deposits);

  useEffect(() => {
    if (!draft.admission_id) return undefined;
    let cancelled = false;
    axios.get(`/api/inpatient/admissions/${draft.admission_id}/deposits`)
      .then((res) => { if (!cancelled) setDeposits(Array.isArray(res.data) ? res.data : []); })
      .catch(() => { /* keep the fallback (deposit id captured at bed assignment) */ });
    return () => { cancelled = true; };
  }, [draft.admission_id]);

  useEffect(() => {
    if (headerReady) return;
    if (settings == null && settingsLoading) return;
    setIncludeHeader(resolveIncludeHeaderForReport(settings, 'consent'));
    setHeaderReady(true);
  }, [settings, settingsLoading, headerReady]);

  const downloadOne = async (doc) => {
    const res = await axios.get(doc.path, {
      responseType: 'blob',
      timeout: 60000,
      params: { include_header: includeHeader ? 'true' : 'false' },
    });
    const url = URL.createObjectURL(new Blob([res.data], { type: 'application/pdf' }));
    const anchor = document.createElement('a');
    anchor.href = url;
    anchor.download = doc.filename;
    document.body.appendChild(anchor);
    anchor.click();
    anchor.remove();
    setTimeout(() => URL.revokeObjectURL(url), 60000);
  };

  const printOne = async (doc) => {
    await printPdfFromUrl(doc.path, {
      params: { include_header: includeHeader ? 'true' : 'false' },
      onError: (message) => toast({
        variant: 'destructive',
        title: 'Print failed',
        description: typeof message === 'string' && message ? message : doc.title,
      }),
    });
  };

  const downloadAll = async () => {
    if (!docs.length || downloading) return;
    setDownloading(true);
    try {
      for (const doc of docs) {
        await downloadOne(doc);
      }
      toast({
        title: 'Downloads started',
        description: `${docs.length} document${docs.length === 1 ? '' : 's'}.`,
      });
    } catch (err) {
      const detail = err.response?.data?.detail;
      toast({
        variant: 'destructive',
        title: 'Download failed',
        description: typeof detail === 'string' ? detail : 'Could not download one of the documents.',
      });
    } finally {
      setDownloading(false);
    }
  };

  return (
    <div className="space-y-4">
      <div className="rounded-lg border border-green-200 bg-green-50 px-3 py-2 text-sm text-green-900">
        Admission <span className="font-semibold">{draft.admission_number || 'created'}</span> is complete.
        Preview each document, or download them together.
      </div>
      <label className="inline-flex items-center gap-2 text-sm cursor-pointer select-none">
        <input
          type="checkbox"
          className="h-4 w-4 rounded border-gray-300"
          checked={includeHeader}
          onChange={(e) => setIncludeHeader(e.target.checked)}
        />
        Include letterhead on printed / downloaded documents
      </label>
      <div className="space-y-2">
        {docs.map((doc) => (
          <div key={doc.key} className="flex items-center justify-between gap-3 border rounded-lg px-3 py-2">
            <div className="flex items-center gap-2 text-sm font-medium">
              <FileText className="h-4 w-4 text-gray-500" />
              {doc.title}
            </div>
            <div className="flex gap-2">
              <Button size="sm" variant="outline" onClick={() => setPreview(doc)}>
                <FileText className="h-4 w-4 mr-1" /> Preview
              </Button>
              <Button size="sm" variant="outline" onClick={() => printOne(doc)}>
                <Printer className="h-4 w-4 mr-1" /> Print
              </Button>
              <Button size="sm" variant="outline" onClick={() => downloadOne(doc).catch(() => {
                toast({ variant: 'destructive', title: 'Download failed', description: doc.title });
              })}>
                <Download className="h-4 w-4 mr-1" /> Download
              </Button>
            </div>
          </div>
        ))}
        {docs.length === 0 && (
          <p className="text-sm text-gray-500">No documents are available for this admission.</p>
        )}
      </div>
      <Button onClick={downloadAll} disabled={!docs.length || downloading}>
        {downloading && <Loader2 className="h-4 w-4 mr-2 animate-spin" />}
        <Download className="h-4 w-4 mr-1" /> Download all
      </Button>
      <PdfPreviewDialog
        open={!!preview}
        onClose={() => setPreview(null)}
        title={preview?.title || 'Document'}
        path={preview?.path || null}
        filename={preview?.filename || 'document.pdf'}
        letterheadReportType={preview?.reportType || 'consent'}
      />
    </div>
  );
};


const DeclarationCard = ({
  title, subtitle, template, signed, onToggle, docNumber,
  patientId, admissionId, roomId, doctorId, referringDoctorId, admissionReason,
}) => {
  const [previewOpen, setPreviewOpen] = useState(false);

  const canPrefill = Boolean(template && patientId && admissionId);

  const previewParams = useMemo(() => {
    if (!canPrefill || !template?.id) return {};
    const params = {
      patient_id: String(patientId),
      template_id: template.id,
      admission_id: parseInt(admissionId, 10),
    };
    if (roomId) params.room_id = parseInt(roomId, 10);
    if (doctorId) params.admitting_doctor_id = parseInt(doctorId, 10);
    if (referringDoctorId) params.referring_doctor_id = parseInt(referringDoctorId, 10);
    if (admissionReason) params.admission_reason = admissionReason;
    if (docNumber) params.doc_number = docNumber;
    return params;
  }, [
    canPrefill, template?.id, patientId, admissionId,
    roomId, doctorId, referringDoctorId, admissionReason, docNumber,
  ]);

  return (
    <div className={
      'border-2 rounded-lg p-3 ' +
      (signed ? 'border-green-500 bg-green-50' : 'border-gray-200')
    }>
      <div className="flex items-start gap-2">
        <FileText className={'h-5 w-5 ' + (signed ? 'text-green-600' : 'text-gray-500')} />
        <div className="flex-1">
          <div className="font-medium text-sm">{title}</div>
          <div className="text-xs text-gray-600">{subtitle}</div>
        </div>
      </div>
      <div className="mt-3 flex flex-wrap gap-2">
        <Button size="sm" variant="outline" onClick={() => setPreviewOpen(true)}
                disabled={!canPrefill}
                title={!admissionId ? 'Create the admission first' : 'Preview and print with letterhead options'}>
          <Printer className="h-4 w-4 mr-1" /> Preview
        </Button>
        <Button size="sm"
                variant={signed ? 'outline' : 'default'}
                onClick={() => onToggle(!signed)}>
          {signed
            ? <><CheckCircle2 className="h-4 w-4 mr-1" /> Signed — undo</>
            : 'Mark signed'}
        </Button>
      </div>
      {signed && (
        <Badge className="bg-green-100 text-green-800 text-xs mt-2">
          ✓ Signature recorded
        </Badge>
      )}
      {docNumber ? (
        <div className="mt-2 rounded bg-blue-50 border border-blue-200 px-2 py-1 text-xs text-blue-800">
          <span className="font-semibold">Doc No: {docNumber}</span>
          <span className="ml-1 text-blue-600">— write this on your physical form if you're not printing ours</span>
        </div>
      ) : (
        <div className="mt-2 text-xs text-gray-400 italic">
          {!template
            ? 'Template not configured — doc number unavailable.'
            : !patientId
              ? 'Doc number appears once patient is selected.'
              : !admissionId
                ? 'Doc number is assigned after the admission is created.'
                : 'Doc number pending — you can still mark signed and complete.'}
        </div>
      )}
      <PdfPreviewDialog
        open={previewOpen}
        onClose={() => setPreviewOpen(false)}
        title={template?.template_name || title}
        path={canPrefill ? '/api/inpatient/consents/preview-pdf' : null}
        params={previewParams}
        filename={`${(title || 'document').toLowerCase().replace(/\s+/g, '-')}-preview.pdf`}
        letterheadReportType="consent"
      />
    </div>
  );
};


const CaseSheetPrintCard = ({ admissionId, printed, onToggle }) => {
  const [previewOpen, setPreviewOpen] = useState(false);

  const canPrint = Boolean(admissionId);
  const pdfPath = canPrint
    ? `/api/inpatient/admissions/${admissionId}/admission-case-sheet/pdf`
    : null;

  return (
    <div className={
      'border-2 rounded-lg p-3 ' +
      (printed ? 'border-green-500 bg-green-50' : 'border-gray-200')
    }>
      <div className="flex items-start gap-2">
        <FileText className={'h-5 w-5 ' + (printed ? 'text-green-600' : 'text-gray-500')} />
        <div className="flex-1">
          <div className="font-medium text-sm">Case Sheet</div>
          <div className="text-xs text-gray-600">Clinical history from previous step</div>
        </div>
      </div>
      <div className="mt-3 flex flex-wrap gap-2">
        <Button size="sm" variant="outline" onClick={() => setPreviewOpen(true)}
                disabled={!canPrint}
                title={!admissionId ? 'Create the admission first' : 'Preview and print with letterhead options'}>
          <Printer className="h-4 w-4 mr-1" /> Preview
        </Button>
        <Button size="sm"
                variant={printed ? 'outline' : 'default'}
                onClick={() => onToggle(!printed)}>
          {printed
            ? <><CheckCircle2 className="h-4 w-4 mr-1" /> Printed — undo</>
            : 'Mark printed'}
        </Button>
      </div>
      {printed && (
        <Badge className="bg-green-100 text-green-800 text-xs mt-2">
          ✓ Case sheet printed
        </Badge>
      )}
      {!admissionId && (
        <div className="mt-2 text-xs text-gray-400 italic">
          Available after the admission is created.
        </div>
      )}
      <PdfPreviewDialog
        open={previewOpen}
        onClose={() => setPreviewOpen(false)}
        title="Case Sheet"
        path={pdfPath}
        filename="case-sheet-preview.pdf"
        letterheadReportType="consent"
      />
    </div>
  );
};


export default AdmitPatientWizard;
