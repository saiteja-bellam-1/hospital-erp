import React, { useCallback, useEffect, useRef, useState } from 'react';
import axios from 'axios';
import { Input } from '../ui/input';
import { Label } from '../ui/label';
import { Textarea } from '../ui/textarea';
import {
  AdminReasonDialog, AdminRowActions, adminOverrideDelete, adminOverrideUpdate,
} from '../admin/AdminOverride';
import { useToast } from '../../hooks/use-toast';
import { fahrenheitToC, isMisfiledFahrenheit, storedTempToF, temperatureError } from '../../utils/bodyTemperature';
import { localDateString, localDateTimeString, localDateTimeToApi } from '../../utils/localDate';

/**
 * Admin (super_admin / hospital_admin) edit + hard-delete for inpatient
 * clinical & admission records. Backend: /api/admin-override/inpatient/<entity>/<id>
 * (backend/app/routes/admin_override_inpatient.py).
 *
 * Usage inside a list:
 *   const adminOv = useAdminRecordOverride((entity, row, mode) => refresh());
 *   ...{adminOv.actions('visits', v)}            // icons only render for admins
 *   ...{adminOv.dialog}                          // render once
 *
 * The edit dialog is driven by ADMIN_OVERRIDE_FIELDS, prefilled from the row,
 * and only sends fields the admin actually changed.
 *
 * Field config:
 *   { name, label, type, rowKey? }
 *   type: 'text' | 'number' | 'textarea' | 'datetime' | 'date' | 'checkbox' | 'select'
 *   select options come from either
 *     options:     ['a', 'b'] or [{ value, label }]           (static)
 *     loadOptions: async (ctx) => [{ value, label }]          (fetched when the dialog opens)
 *       ctx = { row, field, dep, initial, get(key, fetcher) }  — `get` caches per dialog open
 *     numeric: true      → value is sent as a Number (id pickers)
 *     dependsOn: 'name'  → loadOptions re-runs with ctx.dep = form[name]; this
 *                          field is cleared whenever that field changes
 *   A current value missing from the loaded options is still shown ("#12 (current)").
 */

const SHIFT_OPTS = ['morning', 'afternoon', 'night'];

// ---------------------------------------------------------------------------
// Option loaders for id pickers
// ---------------------------------------------------------------------------

const fullName = (u) => [u.first_name, u.last_name].filter(Boolean).join(' ') || u.name || u.full_name || u.username || `User #${u.id}`;

const fetchStaff = (role) => async () => {
  try {
    const r = await axios.get(`/api/inpatient/${role}`);
    return r.data || [];
  } catch (e) {
    if (role !== 'doctors') throw e;
    const r = await axios.get('/api/appointments/doctors');
    return r.data || [];
  }
};

const userOptions = (roles) => async ({ get }) => {
  const lists = await Promise.all(roles.map((role) => get(role, fetchStaff(role)).catch(() => [])));
  const seen = new Set();
  const out = [];
  roles.forEach((role, i) => {
    lists[i].forEach((u) => {
      if (u?.id == null || seen.has(u.id)) return;
      seen.add(u.id);
      const name = fullName(u);
      const prefix = role === 'doctors' && !/^dr\.?\s/i.test(name) ? 'Dr. ' : '';
      const tag = roles.length > 1 ? ` (${role === 'doctors' ? 'doctor' : 'nurse'})` : (u.specialization ? ` — ${u.specialization}` : '');
      out.push({ value: String(u.id), label: `${prefix}${name}${tag}` });
    });
  });
  return out.sort((a, b) => a.label.localeCompare(b.label));
};

const doctorOptions = userOptions(['doctors']);
const nurseOptions = userOptions(['nurses']);
const staffOptions = userOptions(['doctors', 'nurses']);

const roomOptions = async ({ get }) => {
  const [rooms, types] = await Promise.all([
    get('rooms', () => axios.get('/api/inpatient/rooms').then((r) => r.data || [])),
    get('room-types', () => axios.get('/api/inpatient/room-types').then((r) => r.data || [])).catch(() => []),
  ]);
  const typeLabel = Object.fromEntries((types || []).map((t) => [t.value, t.label]));
  return rooms.map((rm) => ({
    value: String(rm.id),
    label: [
      `Room ${rm.room_number}`,
      typeLabel[rm.room_type] || (rm.room_type || '').replace(/_/g, ' '),
      rm.ward || rm.department,
    ].filter(Boolean).join(' · '),
  }));
};

/**
 * Beds of the room chosen in `dependsOn`. `freeOnly` keeps beds that are
 * available / cleaning plus the record's current bed (and, for admissions,
 * beds already held by this admission).
 */
const bedOptions = ({ freeOnly = false, holderId } = {}) => async ({ row, field, dep, initial, get }) => {
  if (!dep) return [];
  const beds = await get(`beds:${dep}`, () => axios.get(`/api/inpatient/rooms/${dep}/beds`).then((r) => r.data || []));
  const roomUnchanged = String(dep) === String(initial[field.dependsOn] ?? '');
  const heldBy = holderId ? holderId(row) : null;
  return beds
    .filter((b) => !freeOnly
      || (roomUnchanged && String(b.id) === initial[field.name])
      || (heldBy != null && b.current_admission_id === heldBy)
      || (['available', 'cleaning'].includes(b.status) && !b.current_admission_id))
    .map((b) => ({ value: String(b.id), label: b.status === 'available' ? b.bed_label : `${b.bed_label} (${b.status})` }));
};

const idSelect = (name, label, loadOptions, extra = {}) => ({ name, label, type: 'select', numeric: true, loadOptions, ...extra });

export const ADMIN_OVERRIDE_FIELDS = {
  admissions: [
    { name: 'admission_date', label: 'Admission date', type: 'datetime' },
    { name: 'admission_type', label: 'Admission type', type: 'select', options: ['emergency', 'elective', 'transfer'] },
    { name: 'status', label: 'Status', type: 'select', options: ['draft', 'admitted', 'discharged', 'transferred', 'cancelled'] },
    idSelect('admitting_doctor_id', 'Admitting doctor', doctorOptions),
    idSelect('attending_physician_id', 'Attending physician', doctorOptions),
    idSelect('referring_doctor_id', 'Referring doctor', doctorOptions),
    idSelect('room_id', 'Room', roomOptions),
    idSelect('bed_id', 'Bed (— = none)', bedOptions({ freeOnly: true, holderId: (row) => row?.id }), { dependsOn: 'room_id' }),
    { name: 'condition_on_admission', label: 'Condition', type: 'select', options: ['stable', 'critical', 'serious'] },
    { name: 'admission_reason', label: 'Reason for admission', type: 'textarea' },
    { name: 'admission_notes', label: 'Notes', type: 'textarea' },
  ],
  'room-types': [
    { name: 'label', label: 'Display name', type: 'text' },
  ],
  beds: [
    { name: 'bed_label', label: 'Bed label', type: 'text' },
    { name: 'status', label: 'Status', type: 'select', options: ['available', 'occupied', 'maintenance', 'cleaning', 'dirty', 'out_of_service'] },
  ],
  maintenance: [
    { name: 'title', label: 'Title', type: 'text' },
    { name: 'issue_type', label: 'Issue type', type: 'select', options: ['electrical', 'plumbing', 'hvac', 'equipment', 'structural', 'cleaning', 'other'] },
    { name: 'priority', label: 'Priority', type: 'text' },
    { name: 'status', label: 'Status', type: 'select', options: ['open', 'in_progress', 'completed', 'deferred'] },
    { name: 'description', label: 'Description', type: 'textarea' },
    { name: 'resolution_notes', label: 'Resolution notes', type: 'textarea' },
  ],
  loa: [
    { name: 'start_datetime', label: 'Start', type: 'datetime' },
    { name: 'expected_return_datetime', label: 'Expected return', type: 'datetime' },
    { name: 'actual_return_datetime', label: 'Actual return', type: 'datetime' },
    { name: 'status', label: 'Status', type: 'select', options: ['active', 'returned', 'no_show', 'cancelled'] },
    { name: 'record_reason', rowKey: 'reason', label: 'LOA reason', type: 'textarea' },
    { name: 'bed_held', label: 'Bed held', type: 'checkbox' },
    { name: 'notes', label: 'Notes', type: 'textarea' },
  ],
  consents: [
    { name: 'consent_type', label: 'Consent type', type: 'select', options: ['surgical', 'anaesthesia', 'blood_transfusion', 'high_risk_procedure', 'general_treatment', 'research', 'face_sheet', 'case_sheet_declaration'] },
    { name: 'procedure_name', label: 'Procedure', type: 'text' },
    { name: 'signed_at', label: 'Signed at', type: 'datetime' },
    { name: 'witness_name', label: 'Witness', type: 'text' },
    { name: 'withdrawn_at', label: 'Withdrawn at (blank = active)', type: 'datetime' },
    { name: 'withdrawal_reason', label: 'Withdrawal reason', type: 'textarea' },
    { name: 'notes', label: 'Notes', type: 'textarea' },
  ],
  documents: [
    { name: 'document_name', label: 'Title', type: 'text' },
    { name: 'document_type', label: 'Category', type: 'select', options: ['consent_form', 'referral_letter', 'insurance_doc', 'lab_report', 'discharge_summary', 'other'] },
    { name: 'notes', label: 'Notes', type: 'textarea' },
  ],
  io: [
    { name: 'recorded_at', label: 'Recorded at', type: 'datetime' },
    { name: 'shift', label: 'Shift', type: 'select', options: SHIFT_OPTS },
    { name: 'io_type', label: 'Type', type: 'select', options: ['intake', 'output'] },
    { name: 'category', label: 'Category', type: 'text' },
    { name: 'amount_ml', label: 'Amount (ml)', type: 'number' },
    { name: 'notes', label: 'Notes', type: 'textarea' },
  ],
  mar: [
    { name: 'status', label: 'Status', type: 'select', options: ['scheduled', 'given', 'missed', 'refused', 'held', 'prn'] },
    { name: 'scheduled_time', label: 'Scheduled time', type: 'datetime' },
    { name: 'administered_at', label: 'Administered at', type: 'datetime' },
    { name: 'dose_given', label: 'Dose given', type: 'text' },
    { name: 'route', label: 'Route', type: 'text' },
    { name: 'reason_if_not_given', label: 'Reason if not given', type: 'textarea' },
    { name: 'notes', label: 'Notes', type: 'textarea' },
  ],
  visits: [
    { name: 'visit_datetime', label: 'Visit time', type: 'datetime' },
    { name: 'visit_type', label: 'Visit type', type: 'select', options: ['doctor_visit', 'duty_doctor_visit', 'nurse_visit', 'procedure'] },
    idSelect('visitor_id', 'Visitor', staffOptions),
    { name: 'charge_amount', label: 'Charge (₹)', type: 'number' },
    { name: 'notes', label: 'Notes', type: 'textarea' },
  ],
  vitals: [
    { name: 'recorded_at', label: 'Recorded at', type: 'datetime' },
    { name: 'bp_systolic', label: 'BP systolic', type: 'number' },
    { name: 'bp_diastolic', label: 'BP diastolic', type: 'number' },
    { name: 'heart_rate', label: 'Heart rate', type: 'number' },
    { name: 'respiratory_rate', label: 'Resp. rate', type: 'number' },
    { name: 'temperature_c', label: 'Temp (°F)', type: 'number', fromApi: storedTempToF, toApi: fahrenheitToC, check: temperatureError, resave: isMisfiledFahrenheit },
    { name: 'spo2', label: 'SpO₂', type: 'number' },
    { name: 'blood_glucose', label: 'Blood glucose', type: 'number' },
    { name: 'pain_score', label: 'Pain score', type: 'number' },
    { name: 'notes', label: 'Notes', type: 'textarea' },
  ],
  'nursing-notes': [
    { name: 'shift', label: 'Shift', type: 'select', options: SHIFT_OPTS },
    { name: 'note_type', label: 'Type', type: 'select', options: ['observation', 'medication', 'vitals', 'procedure', 'handover', 'general'] },
    { name: 'content', label: 'Note', type: 'textarea' },
  ],
  reservations: [
    { name: 'reserved_for_date', label: 'Reserved for', type: 'datetime' },
    { name: 'patient_name_cache', label: 'Patient name', type: 'text' },
    { name: 'status', label: 'Status', type: 'select', options: ['active', 'converted', 'cancelled', 'expired'] },
    idSelect('room_id', 'Room', roomOptions),
    idSelect('bed_id', 'Bed (— = any in room)', bedOptions({ freeOnly: true }), { dependsOn: 'room_id' }),
    { name: 'notes', label: 'Notes', type: 'textarea' },
  ],
  transfers: [
    { name: 'transferred_at', label: 'Transferred at', type: 'datetime' },
    { name: 'status', label: 'Status', type: 'select', options: ['completed', 'pending', 'accepted', 'cancelled'] },
    { name: 'transfer_type', label: 'Type', type: 'select', options: ['bed_change', 'room_change', 'ward_change'] },
    idSelect('from_room_id', 'From room', roomOptions),
    idSelect('from_bed_id', 'From bed', bedOptions(), { dependsOn: 'from_room_id' }),
    idSelect('to_room_id', 'To room', roomOptions),
    idSelect('to_bed_id', 'To bed', bedOptions(), { dependsOn: 'to_room_id' }),
    idSelect('accepting_doctor_id', 'Accepting doctor', doctorOptions),
    idSelect('accepting_nurse_id', 'Accepting nurse', nurseOptions),
    { name: 'record_reason', rowKey: 'reason', label: 'Transfer reason', type: 'textarea' },
    { name: 'transfer_note', label: 'Transfer note', type: 'textarea' },
    { name: 'from_room_charge_per_day', label: 'From rate/day', type: 'number' },
    { name: 'to_room_charge_per_day', label: 'To rate/day', type: 'number' },
  ],
  'nurse-assignments': [
    idSelect('nurse_id', 'Nurse', nurseOptions),
    { name: 'shift', label: 'Shift', type: 'select', options: SHIFT_OPTS },
    { name: 'assignment_date', label: 'Date', type: 'datetime' },
    { name: 'notes', label: 'Notes', type: 'textarea' },
  ],
  ot: [
    { name: 'procedure_name', label: 'Procedure', type: 'text' },
    idSelect('surgeon_id', 'Surgeon', doctorOptions),
    idSelect('anaesthetist_id', 'Anaesthetist', doctorOptions),
    { name: 'scheduled_date', label: 'Scheduled', type: 'datetime' },
    { name: 'ot_room_number', label: 'OT room', type: 'text' },
    { name: 'status', label: 'Status', type: 'select', options: ['scheduled', 'in_progress', 'completed', 'cancelled', 'postponed'] },
    { name: 'surgeon_fee', label: 'Surgeon fee', type: 'number' },
    { name: 'anaesthetist_fee', label: 'Anaesthetist fee', type: 'number' },
    { name: 'ot_room_charge', label: 'OT room charge', type: 'number' },
    { name: 'equipment_charge', label: 'Equipment', type: 'number' },
    { name: 'consumables_charge', label: 'Consumables', type: 'number' },
    { name: 'procedure_charge', label: 'Procedure charge', type: 'number' },
    { name: 'other_charges', label: 'Other', type: 'number' },
  ],
  discharges: [
    { name: 'discharge_date', label: 'Discharge date', type: 'datetime' },
    { name: 'discharge_type', label: 'Discharge type', type: 'select', options: ['normal', 'against_advice', 'transfer', 'death'] },
    { name: 'condition_on_discharge', label: 'Condition', type: 'text' },
    { name: 'diagnosis_on_discharge', label: 'Diagnosis', type: 'textarea' },
    { name: 'follow_up_instructions', label: 'Follow-up instructions', type: 'textarea' },
  ],
  mortality: [
    { name: 'cause_of_death', label: 'Cause of death', type: 'textarea' },
    { name: 'time_of_death', label: 'Time of death', type: 'datetime' },
    { name: 'death_certificate_number', label: 'Certificate no.', type: 'text' },
    { name: 'mlc_required', label: 'MLC required', type: 'checkbox' },
    { name: 'mlc_number', label: 'MLC no.', type: 'text' },
    { name: 'autopsy_done', label: 'Autopsy done', type: 'checkbox' },
    { name: 'body_handed_over_to', label: 'Body handed over to', type: 'text' },
  ],
  handovers: [
    { name: 'handover_date', label: 'Handover time', type: 'datetime' },
    { name: 'from_shift', label: 'From shift', type: 'select', options: SHIFT_OPTS },
    idSelect('from_nurse_id', 'Handed over by', nurseOptions),
    idSelect('to_nurse_id', 'Received by (— = none)', nurseOptions),
    { name: 'acknowledged_at', label: 'Acknowledged at (blank = pending)', type: 'datetime' },
    { name: 'patient_status_summary', label: 'Patient status', type: 'textarea' },
    { name: 'pending_tasks', label: 'Pending tasks', type: 'textarea' },
    { name: 'alerts_to_watch', label: 'Alerts to watch', type: 'textarea' },
    { name: 'family_communication', label: 'Family communication', type: 'textarea' },
    { name: 'on_call_contacts', label: 'On-call contacts', type: 'textarea' },
    { name: 'notes', label: 'Notes', type: 'textarea' },
  ],
  'code-blue': [
    { name: 'event_type', label: 'Event type', type: 'select', options: [{ value: 'code_blue', label: 'Code Blue' }, { value: 'rrt', label: 'Rapid response (RRT)' }] },
    { name: 'event_datetime', label: 'Event time', type: 'datetime' },
    { name: 'location', label: 'Location', type: 'text' },
    { name: 'outcome', label: 'Outcome', type: 'select', options: ['rosc', 'transferred_icu', 'expired', 'false_alarm'] },
    idSelect('activated_by_id', 'Activated by', staffOptions),
    { name: 'response_time_seconds', label: 'Response time (seconds)', type: 'number' },
    { name: 'team_members', label: 'Team members', type: 'textarea' },
    { name: 'interventions', label: 'Interventions', type: 'textarea' },
    { name: 'debrief_notes', label: 'Debrief notes', type: 'textarea' },
  ],
  'gate-passes': [
    { name: 'pass_number', label: 'Pass number', type: 'text' },
    { name: 'generated_at', label: 'Generated at', type: 'datetime' },
    { name: 'vehicle_no', label: 'Vehicle no.', type: 'text' },
    { name: 'attendant_name', label: 'Attendant', type: 'text' },
    { name: 'attendant_relationship', label: 'Relationship', type: 'text' },
    { name: 'outstanding_at_issue', label: 'Outstanding at issue (₹)', type: 'number' },
    { name: 'override_balance', label: 'Balance overridden', type: 'checkbox' },
    { name: 'override_reason', label: 'Override reason', type: 'textarea' },
    { name: 'notes', label: 'Notes', type: 'textarea' },
  ],
  dama: [
    idSelect('attending_doctor_id', 'Attending doctor', doctorOptions),
    { name: 'language_used', label: 'Language used', type: 'text' },
    { name: 'signed_by', label: 'Signed by', type: 'select', options: ['patient', 'guardian'] },
    { name: 'guardian_name', label: 'Guardian name', type: 'text' },
    { name: 'guardian_relationship', label: 'Guardian relationship', type: 'text' },
    { name: 'witness_name', label: 'Witness', type: 'text' },
    { name: 'witness_designation', label: 'Witness designation', type: 'text' },
    { name: 'patient_acknowledges_advice', label: 'Acknowledges advice', type: 'checkbox' },
    { name: 'patient_absolves_hospital', label: 'Absolves hospital', type: 'checkbox' },
    { name: 'medical_advice_given', label: 'Medical advice given', type: 'textarea' },
    { name: 'risks_explained', label: 'Risks explained', type: 'textarea' },
    { name: 'notes', label: 'Notes', type: 'textarea' },
  ],
  'body-release': [
    { name: 'mortuary_slot', label: 'Mortuary slot', type: 'text' },
    { name: 'body_in_mortuary_at', label: 'In mortuary at', type: 'datetime' },
    { name: 'body_out_mortuary_at', label: 'Out of mortuary at', type: 'datetime' },
    { name: 'embalming_done', label: 'Embalming done', type: 'checkbox' },
    { name: 'embalming_at', label: 'Embalmed at', type: 'datetime' },
    { name: 'embalmed_by', label: 'Embalmed by', type: 'text' },
    { name: 'post_mortem_required', label: 'Post-mortem required', type: 'checkbox' },
    { name: 'pm_report_received', label: 'PM report received', type: 'checkbox' },
    { name: 'pm_hospital', label: 'PM hospital', type: 'text' },
    { name: 'pm_doctor', label: 'PM doctor', type: 'text' },
    { name: 'pm_referred_at', label: 'PM referred at', type: 'datetime' },
    { name: 'pm_completed_at', label: 'PM completed at', type: 'datetime' },
    { name: 'pm_report_number', label: 'PM report no.', type: 'text' },
    { name: 'police_noc_required', label: 'Police NOC required', type: 'checkbox' },
    { name: 'police_noc_received', label: 'Police NOC received', type: 'checkbox' },
    { name: 'police_noc_number', label: 'Police NOC no.', type: 'text' },
    { name: 'police_noc_received_at', label: 'NOC received at', type: 'datetime' },
    { name: 'body_released', label: 'Body released', type: 'checkbox' },
    { name: 'body_released_at', label: 'Released at', type: 'datetime' },
    { name: 'released_to_name', label: 'Released to', type: 'text' },
    { name: 'released_to_relationship', label: 'Relationship', type: 'text' },
    { name: 'released_to_phone', label: 'Phone', type: 'text' },
    { name: 'released_to_id_proof_type', label: 'ID proof type', type: 'select', options: ['aadhar', 'voter', 'license', 'passport', 'other'] },
    { name: 'released_to_id_proof_number', label: 'ID proof no.', type: 'text' },
    { name: 'witness_name', label: 'Witness', type: 'text' },
    { name: 'witness_phone', label: 'Witness phone', type: 'text' },
    { name: 'witness_id_proof', label: 'Witness ID proof', type: 'text' },
    { name: 'released_to_address', label: 'Address', type: 'textarea' },
    { name: 'transport_details', label: 'Transport details', type: 'textarea' },
    { name: 'notes', label: 'Notes', type: 'textarea' },
  ],
  'food-orders': [
    { name: 'meal_date', label: 'Meal date', type: 'date' },
    { name: 'meal_type', label: 'Meal', type: 'select', options: ['breakfast', 'lunch', 'dinner', 'snacks'] },
    { name: 'status', label: 'Status', type: 'select', options: ['ordered', 'delivered', 'cancelled'] },
    { name: 'price', label: 'Price (₹)', type: 'number' },
    { name: 'diet_preference', label: 'Diet preference', type: 'text' },
    { name: 'cancelled_reason', label: 'Cancellation reason', type: 'text' },
    { name: 'notes', label: 'Notes', type: 'textarea' },
  ],
};

// Entities whose edit form is long enough to need a wider dialog.
const WIDE_ENTITIES = new Set(['admissions', 'body-release', 'dama', 'handovers', 'transfers', 'ot']);

export const ADMIN_OVERRIDE_LABELS = {
  admissions: 'admission', 'room-types': 'room type', beds: 'bed', maintenance: 'maintenance issue',
  loa: 'leave of absence', handovers: 'shift handover', 'code-blue': 'code blue event',
  'gate-passes': 'gate pass', dama: 'DAMA record', discharges: 'discharge', mortality: 'mortality details',
  'body-release': 'body release record', consents: 'consent', documents: 'document', io: 'I/O entry',
  mar: 'MAR entry', visits: 'visit', vitals: 'vitals entry', 'nursing-notes': 'nursing note',
  reservations: 'bed reservation', transfers: 'transfer', 'nurse-assignments': 'nurse assignment',
  ot: 'OT schedule', 'food-orders': 'food order',
};

const DELETE_NOTES = {
  admissions: 'Permanently deletes the admission and every record attached to it (visits, vitals, notes, MAR, documents, deposits, bills, discharge, …) and frees the bed. Lab orders and pharmacy prescriptions are kept but unlinked.',
  discharges: 'Undoes the discharge: the patient goes back to "admitted" and re-occupies the bed (fails if the bed was given to someone else).',
  mortality: 'Clears the mortality details on the discharge record. The discharge itself stays.',
  transfers: 'Removes the transfer from history only — the patient is NOT moved back. Room-rate segments for unbilled stay follow the remaining history.',
  visits: 'Hard delete. If the visit is on a bill, the bill total is recalculated.',
  ot: 'Hard delete. If the OT charges are on a bill, the bill total is recalculated.',
  'food-orders': 'Hard delete. If the meal is on a bill, the bill total is recalculated.',
  beds: 'Hard delete, even with history. Admissions keep their bed number text; room counts are recalculated.',
  dama: 'Deletes the DAMA form only. The discharge stays recorded as "against advice".',
  'body-release': 'Deletes the body release record. Opening Body Release again for this death starts a fresh record.',
  'gate-passes': 'Deletes the gate pass. A new one can be generated from discharge checkout.',
};

const normOption = (o) => (typeof o === 'string' ? { value: o, label: o.replace(/_/g, ' ') } : o);

const toInput = (f, v) => {
  if (f.type === 'checkbox') return !!v;
  if (v === null || v === undefined) return '';
  if (f.fromApi) return String(f.fromApi(v));
  if (f.type === 'datetime') return localDateTimeString(v);
  if (f.type === 'date') return typeof v === 'string' ? v.slice(0, 10) : localDateString(new Date(v));
  return String(v);
};

const toApi = (f, v) => {
  if (f.type === 'checkbox') return !!v;
  if (v === '' || v === null || v === undefined) return null;
  if (f.toApi) return f.toApi(v);
  if (f.type === 'number' || f.numeric) return Number(v);
  if (f.type === 'datetime') return localDateTimeToApi(v);
  return v;
};

export const useAdminRecordOverride = (onDone) => {
  const { toast } = useToast();
  const [target, setTarget] = useState(null); // { entity, row, mode, id }
  const [form, setForm] = useState({});
  const [initial, setInitial] = useState({});
  const [optionState, setOptionState] = useState({}); // field name -> { loading, options, error }
  const cacheRef = useRef(new Map());

  const open = useCallback((entity, row, mode, id) => {
    const fields = ADMIN_OVERRIDE_FIELDS[entity] || [];
    const init = {};
    fields.forEach((f) => { init[f.name] = toInput(f, row?.[f.rowKey || f.name]); });
    cacheRef.current = new Map(); // fresh lists (rooms / beds change) on every open
    setOptionState({});
    setInitial(init);
    setForm(init);
    setTarget({ entity, row, mode, id: id ?? row?.id, seq: Date.now() });
  }, []);

  const actions = (entity, row, opts = {}) => (
    <AdminRowActions
      onEdit={opts.noEdit || !ADMIN_OVERRIDE_FIELDS[entity] ? undefined : () => open(entity, row, 'edit', opts.id)}
      onDelete={opts.noDelete ? undefined : () => open(entity, row, 'delete', opts.id)}
      editLabel={opts.editLabel || 'Edit'}
      deleteLabel={opts.deleteLabel || 'Delete'}
    />
  );

  const confirm = async (reason) => {
    const { entity, id, mode, row } = target;
    const url = `/api/admin-override/inpatient/${entity}/${encodeURIComponent(id)}`;
    const label = ADMIN_OVERRIDE_LABELS[entity] || 'record';
    let res;
    if (mode === 'edit') {
      const payload = {};
      (ADMIN_OVERRIDE_FIELDS[entity] || []).forEach((f) => {
        // An old °F number stored as °C reads right on screen but still needs saving.
        if (form[f.name] === initial[f.name] && !f.resave?.(row?.[f.name])) return;
        const problem = f.check?.(form[f.name]);
        if (problem) throw new Error(problem);
        payload[f.name] = toApi(f, form[f.name]);
      });
      if (!Object.keys(payload).length) throw new Error('Nothing changed');
      res = await adminOverrideUpdate(url, reason, payload);
    } else {
      res = await adminOverrideDelete(url, reason);
    }
    const bill = res?.data?.bill;
    toast({
      title: mode === 'edit' ? `Updated ${label}` : `Deleted ${label}`,
      description: bill?.total_after !== undefined
        ? `Bill ${bill.bill_number} recalculated: ₹${bill.total_before} → ₹${bill.total_after}`
        : 'Recorded in the audit log.',
    });
    setTarget(null);
    onDone?.(entity, row, mode, res?.data);
  };

  const fields = target?.mode === 'edit' ? (ADMIN_OVERRIDE_FIELDS[target.entity] || []) : [];
  const label = target ? (ADMIN_OVERRIDE_LABELS[target.entity] || 'record') : '';
  const set = (name, v) => setForm((p) => {
    const next = { ...p, [name]: v };
    // Clear dependants (e.g. bed when the room changes).
    fields.forEach((f) => { if (f.dependsOn === name && p[name] !== v) next[f.name] = ''; });
    return next;
  });

  // Load option lists for id pickers. Re-runs when a dependency value changes
  // (bed list follows the selected room); fetches are cached per dialog open.
  const loadable = fields.filter((f) => f.loadOptions);
  const depSignature = loadable.length === 0 ? '' : `${target.seq}#` + loadable.map((f) => `${f.name}=${f.dependsOn ? form[f.dependsOn] ?? '' : ''}`).join('|');
  const loadCtxRef = useRef({});
  loadCtxRef.current = { loadable, form, initial, row: target?.row };
  useEffect(() => {
    if (!depSignature) return undefined;
    let cancelled = false;
    const { loadable: list, form: f0, initial: init, row } = loadCtxRef.current;
    const get = (key, fetcher) => {
      const cache = cacheRef.current;
      if (!cache.has(key)) {
        cache.set(key, fetcher().catch((e) => { cache.delete(key); throw e; }));
      }
      return cache.get(key);
    };
    list.forEach((field) => {
      const dep = field.dependsOn ? f0[field.dependsOn] : undefined;
      setOptionState((p) => ({ ...p, [field.name]: { ...(p[field.name] || {}), loading: true, error: false } }));
      Promise.resolve(field.loadOptions({ row, field, dep, initial: init, get }))
        .then((options) => {
          if (!cancelled) setOptionState((p) => ({ ...p, [field.name]: { loading: false, options: options || [] } }));
        })
        .catch(() => {
          if (!cancelled) setOptionState((p) => ({ ...p, [field.name]: { loading: false, options: [], error: true } }));
        });
    });
    return () => { cancelled = true; };
  }, [depSignature]);

  const selectOptions = (f) => {
    const st = optionState[f.name] || {};
    const opts = (f.options || st.options || []).map(normOption);
    // Keep the stored value visible even when it is not in the loaded list
    // (inactive user, other role, inactive room, occupied bed in another room…).
    const extra = [];
    [initial[f.name], form[f.name]].forEach((v) => {
      if (v !== '' && v != null && !opts.some((o) => o.value === v) && !extra.some((o) => o.value === v)) {
        const keepCurrent = v === initial[f.name] && (!f.dependsOn || form[f.dependsOn] === initial[f.dependsOn]);
        if (keepCurrent || v === form[f.name]) extra.push({ value: v, label: `#${v} (current)` });
      }
    });
    return { opts: [...extra, ...opts], loading: !!st.loading, error: !!st.error };
  };

  const renderSelect = (f) => {
    const { opts, loading, error } = selectOptions(f);
    const needsDep = f.dependsOn && !form[f.dependsOn];
    return (
      <>
        <select
          className="w-full h-9 rounded-md border border-input bg-background px-2 text-sm"
          value={form[f.name] ?? ''}
          disabled={loading && !opts.length}
          onChange={(e) => set(f.name, e.target.value)}
        >
          <option value="">{loading ? 'Loading…' : '—'}</option>
          {opts.map((o) => <option key={o.value} value={o.value}>{o.label}</option>)}
        </select>
        {error && <p className="text-[11px] text-red-600">Could not load the list.</p>}
        {!loading && !error && f.loadOptions && !opts.length && (
          <p className="text-[11px] text-gray-500">{needsDep ? 'Pick the room first.' : 'Nothing to choose from.'}</p>
        )}
      </>
    );
  };

  const dialog = (
    <AdminReasonDialog
      open={!!target}
      mode={target?.mode}
      title={target ? `${target.mode === 'edit' ? 'Edit' : 'Delete'} ${label}` : ''}
      description={target?.mode === 'delete' ? (DELETE_NOTES[target.entity] || undefined) : undefined}
      confirmLabel={target?.entity === 'discharges' && target?.mode === 'delete' ? 'Undo discharge' : undefined}
      maxWidth={target?.mode === 'edit' && WIDE_ENTITIES.has(target.entity) ? 'max-w-2xl' : undefined}
      onCancel={() => setTarget(null)}
      onConfirm={confirm}
    >
      {fields.length > 0 && (
        <div className="grid grid-cols-2 gap-3">
          {fields.map((f) => (
            <div key={f.name} className={f.type === 'textarea' ? 'col-span-2 space-y-1' : 'space-y-1'}>
              {f.type === 'checkbox' ? (
                <label className="flex items-center gap-2 text-sm mt-6">
                  <input type="checkbox" checked={!!form[f.name]} onChange={(e) => set(f.name, e.target.checked)} />
                  {f.label}
                </label>
              ) : (
                <>
                  <Label className="text-xs">{f.label}</Label>
                  {f.type === 'textarea' && (
                    <Textarea rows={2} value={form[f.name] ?? ''} onChange={(e) => set(f.name, e.target.value)} />
                  )}
                  {f.type === 'select' && renderSelect(f)}
                  {['text', 'number', 'datetime', 'date'].includes(f.type) && (
                    <Input
                      type={f.type === 'datetime' ? 'datetime-local' : f.type}
                      step={f.type === 'number' ? 'any' : undefined}
                      value={form[f.name] ?? ''}
                      onChange={(e) => set(f.name, e.target.value)}
                    />
                  )}
                </>
              )}
            </div>
          ))}
        </div>
      )}
    </AdminReasonDialog>
  );

  return { actions, dialog, open };
};

export default useAdminRecordOverride;
