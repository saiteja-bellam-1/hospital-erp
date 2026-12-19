import React, { useCallback, useEffect, useState } from 'react';
import axios from 'axios';
import { ChevronDown, ChevronRight, Loader2, RefreshCw } from 'lucide-react';
import { Badge } from '../ui/badge';
import { Button } from '../ui/button';
import { useAdminRecordOverride } from './AdminRecordOverride';

/**
 * Read-only lists of the per-admission records that have no other list in the
 * UI: shift handovers, Code Blue / RRT events, gate pass, DAMA form, body
 * release and meal-plan food orders. Super / hospital admins get the
 * edit + delete overrides (backend: /api/admin-override/inpatient/<entity>/<id>).
 *
 * Props:
 *   admission  { id, status, discharge_type }
 *   can(key)   inpatient permission check (defaults to "allowed"; a 403 from
 *              the list endpoint hides that section anyway)
 */

const fmtDt = (v) => {
  if (!v) return '—';
  const d = new Date(v);
  return Number.isNaN(d.getTime()) ? String(v) : d.toLocaleString();
};
const fmtDate = (v) => {
  if (!v) return '—';
  const d = new Date(`${String(v).slice(0, 10)}T00:00:00`);
  return Number.isNaN(d.getTime()) ? String(v) : d.toLocaleDateString();
};
const pretty = (v) => (v ? String(v).replace(/_/g, ' ') : '—');

// Section loaders. Each returns an array of rows; `null` = hidden (no access).
const asList = (data) => (Array.isArray(data) ? data : (data ? [data] : []));
const swallow = (notFoundEmpty) => (err) => {
  const code = err?.response?.status;
  if (code === 403) return null;
  if (code === 404 && notFoundEmpty) return [];
  throw err;
};

const Section = ({ title, count, open, onToggle, loading, error, hidden, children, extra }) => {
  if (hidden) return null;
  return (
    <div className="border rounded-lg">
      <button
        type="button"
        className="w-full flex items-center justify-between px-3 py-2 text-sm font-medium hover:bg-gray-50"
        onClick={onToggle}
      >
        <span className="flex items-center gap-1.5">
          {open ? <ChevronDown className="h-4 w-4" /> : <ChevronRight className="h-4 w-4" />}
          {title}
          {count != null && <Badge variant="outline" className="text-[10px] ml-1">{count}</Badge>}
        </span>
        {loading && <Loader2 className="h-3.5 w-3.5 animate-spin text-gray-400" />}
      </button>
      {open && (
        <div className="px-3 pb-3 space-y-2">
          {extra}
          {error ? <p className="text-xs text-red-600">Could not load.</p> : children}
        </div>
      )}
    </div>
  );
};

const Row = ({ children, actions }) => (
  <div className="border rounded p-2 text-xs flex justify-between items-start gap-2">
    <div className="min-w-0 flex-1 space-y-0.5">{children}</div>
    {actions}
  </div>
);

const Empty = ({ children }) => <p className="text-xs text-gray-500 py-1">{children}</p>;

const SECTIONS = ['handovers', 'code-blue', 'gate-passes', 'dama', 'body-release', 'food-orders'];

const AdmissionRecordsPanel = ({ admission, can = () => true }) => {
  const admissionId = admission?.id;
  const isDischarged = admission?.status === 'discharged';
  // Admission payloads don't always carry discharge_type; resolve it from the
  // discharge record so DAMA / body release only show where they apply.
  const [fetchedType, setFetchedType] = useState(null);
  useEffect(() => {
    setFetchedType(null);
    if (!admissionId || !isDischarged || admission?.discharge_type) return undefined;
    let cancelled = false;
    axios.get(`/api/inpatient/admissions/${admissionId}/discharge`)
      .then((r) => { if (!cancelled) setFetchedType(r.data?.discharge_type || ''); })
      .catch(() => { if (!cancelled) setFetchedType(''); });
    return () => { cancelled = true; };
  }, [admissionId, isDischarged, admission?.discharge_type]);
  const dischargeType = admission?.discharge_type || fetchedType;
  const isDeath = dischargeType === 'death';
  const isDama = dischargeType === 'against_advice';

  const [data, setData] = useState({});       // entity -> rows | null (hidden)
  const [loading, setLoading] = useState({});
  const [errors, setErrors] = useState({});
  const [openMap, setOpenMap] = useState({ handovers: true, 'code-blue': true });

  const loaders = {
    handovers: () => axios.get(`/api/inpatient/admissions/${admissionId}/handovers`, { params: { limit: 100 } })
      .then((r) => asList(r.data)),
    // No per-admission endpoint: last year's hospital events, filtered here.
    'code-blue': () => axios.get('/api/inpatient/code-blue', { params: { days: 365 } })
      .then((r) => asList(r.data).filter((e) => e.admission_id === admissionId)),
    'gate-passes': () => axios.get(`/api/inpatient/admissions/${admissionId}/gate-pass`).then((r) => asList(r.data)),
    dama: () => axios.get(`/api/inpatient/admissions/${admissionId}/dama`).then((r) => asList(r.data)),
    // Returns unsaved defaults (id = null) until body-release details are recorded.
    'body-release': () => axios.get(`/api/inpatient/admissions/${admissionId}/body-release`)
      .then((r) => asList(r.data).filter((b) => b && b.id != null)),
    'food-orders': () => axios.get(`/api/inpatient/admissions/${admissionId}/food-orders`).then((r) => asList(r.data)),
  };

  const visible = {
    handovers: can('view_occupancy'),
    'code-blue': can('view_occupancy'),
    'gate-passes': can('view_occupancy') && isDischarged,
    dama: can('view_occupancy') && isDama,
    'body-release': can('view_mortality') && isDeath,
    'food-orders': can('view_food_orders'),
  };

  const load = useCallback(async (entity) => {
    if (!admissionId) return;
    setLoading((p) => ({ ...p, [entity]: true }));
    setErrors((p) => ({ ...p, [entity]: false }));
    try {
      const rows = await loaders[entity]().catch(swallow(entity === 'dama' || entity === 'gate-passes'));
      setData((p) => ({ ...p, [entity]: rows }));
    } catch {
      setErrors((p) => ({ ...p, [entity]: true }));
    } finally {
      setLoading((p) => ({ ...p, [entity]: false }));
    }
  // loaders close over admissionId only
  // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [admissionId]);

  const visibleKey = SECTIONS.filter((e) => visible[e]).join(',');
  useEffect(() => {
    setData({});
    setErrors({});
    if (!admissionId) return;
    visibleKey.split(',').filter(Boolean).forEach((e) => load(e));
  }, [admissionId, visibleKey, load]);

  const toggle = (entity) => {
    const next = !openMap[entity];
    if (next && data[entity] === undefined && !loading[entity]) load(entity);
    setOpenMap((p) => ({ ...p, [entity]: next }));
  };

  const adminOv = useAdminRecordOverride((entity) => {
    load(entity);
  });

  if (!admissionId) return null;
  const rows = (e) => data[e] || [];
  const sectionProps = (e, title) => ({
    title,
    count: Array.isArray(data[e]) ? data[e].length : null,
    open: !!openMap[e],
    onToggle: () => toggle(e),
    loading: !!loading[e],
    error: !!errors[e],
    hidden: !visible[e] || data[e] === null,
  });

  return (
    <div className="space-y-2">
      <div className="flex justify-between items-center">
        <p className="text-xs text-gray-500">Handovers, emergencies, discharge paperwork and meal orders for this admission.</p>
        <Button
          size="sm" variant="ghost" className="h-7"
          onClick={() => SECTIONS.filter((e) => visible[e]).forEach((e) => load(e))}
        >
          <RefreshCw className="h-3.5 w-3.5 mr-1" /> Refresh
        </Button>
      </div>

      <Section {...sectionProps('handovers', 'Shift handovers')}>
        {rows('handovers').length === 0 ? <Empty>No handovers filed.</Empty> : rows('handovers').map((h) => (
          <Row key={h.id} actions={adminOv.actions('handovers', h)}>
            <div className="font-medium">
              {fmtDt(h.handover_date)} · <span className="capitalize">{h.from_shift}</span> shift
              {h.acknowledged_at
                ? <Badge className="ml-2 text-[10px] bg-green-100 text-green-800">Acknowledged</Badge>
                : <Badge variant="outline" className="ml-2 text-[10px]">Pending</Badge>}
            </div>
            <div className="text-gray-600">From {h.from_nurse_name || '—'} → {h.to_nurse_name || '—'}</div>
            {h.patient_status_summary && <div className="text-gray-700 whitespace-pre-wrap">{h.patient_status_summary}</div>}
            {h.pending_tasks && <div className="text-gray-500 whitespace-pre-wrap"><b>Pending:</b> {h.pending_tasks}</div>}
            {h.alerts_to_watch && <div className="text-orange-700 whitespace-pre-wrap"><b>Alerts:</b> {h.alerts_to_watch}</div>}
          </Row>
        ))}
      </Section>

      <Section {...sectionProps('code-blue', 'Code Blue / RRT (last 12 months)')}>
        {rows('code-blue').length === 0 ? <Empty>No Code Blue or RRT events.</Empty> : rows('code-blue').map((c) => (
          <Row key={c.id} actions={adminOv.actions('code-blue', c)}>
            <div className="font-medium">
              {c.event_type === 'rrt' ? 'RRT' : 'Code Blue'} · {fmtDt(c.event_datetime)}
              <Badge variant="outline" className="ml-2 text-[10px] capitalize">{pretty(c.outcome)}</Badge>
            </div>
            <div className="text-gray-600">
              {c.location}
              {c.response_time_seconds != null && <> · response {c.response_time_seconds}s</>}
              {c.activated_by_name && <> · by {c.activated_by_name}</>}
            </div>
            {c.interventions && <div className="text-gray-700 whitespace-pre-wrap">{c.interventions}</div>}
          </Row>
        ))}
      </Section>

      <Section {...sectionProps('gate-passes', 'Gate pass')}>
        {rows('gate-passes').length === 0 ? <Empty>No gate pass issued.</Empty> : rows('gate-passes').map((g) => (
          <Row key={g.id} actions={adminOv.actions('gate-passes', g)}>
            <div className="font-medium">
              {g.pass_number} · {fmtDt(g.generated_at)}
              {g.override_balance && <Badge className="ml-2 text-[10px] bg-orange-100 text-orange-800">Balance overridden</Badge>}
            </div>
            <div className="text-gray-600">
              Attendant {g.attendant_name || '—'}{g.attendant_relationship ? ` (${g.attendant_relationship})` : ''}
              {g.vehicle_no && <> · vehicle {g.vehicle_no}</>}
              {' '}· outstanding ₹{Number(g.outstanding_at_issue || 0).toFixed(2)}
            </div>
            {g.override_reason && <div className="text-gray-500">Override: {g.override_reason}</div>}
          </Row>
        ))}
      </Section>

      <Section {...sectionProps('dama', 'DAMA form')}>
        {rows('dama').length === 0 ? <Empty>No DAMA form recorded.</Empty> : rows('dama').map((d) => (
          <Row key={d.id} actions={adminOv.actions('dama', d)}>
            <div className="font-medium">
              Signed by {pretty(d.signed_by)}{d.signed_by === 'guardian' && d.guardian_name ? ` — ${d.guardian_name}` : ''}
              {' '}· {fmtDt(d.created_at)}
            </div>
            <div className="text-gray-600">
              {d.attending_doctor_name || '—'} · witness {d.witness_name || '—'}{d.witness_designation ? ` (${d.witness_designation})` : ''}
            </div>
            {d.risks_explained && <div className="text-gray-700 whitespace-pre-wrap"><b>Risks:</b> {d.risks_explained}</div>}
          </Row>
        ))}
      </Section>

      <Section {...sectionProps('body-release', 'Body release')}>
        {(rows('body-release').length === 0
          ? <Empty>No body release details recorded yet.</Empty>
          : rows('body-release').map((b) => (
            <Row key={b.id} actions={adminOv.actions('body-release', b)}>
              <div className="font-medium">
                {b.body_released ? `Released ${fmtDt(b.body_released_at)}` : 'In mortuary'}
                {b.mortuary_slot && <> · slot {b.mortuary_slot}</>}
              </div>
              <div className="text-gray-600">
                {b.released_to_name ? `To ${b.released_to_name}${b.released_to_relationship ? ` (${b.released_to_relationship})` : ''}` : 'Not handed over'}
                {b.post_mortem_required && <> · PM {b.pm_report_received ? 'report received' : 'pending'}</>}
                {b.police_noc_required && <> · NOC {b.police_noc_received ? 'received' : 'pending'}</>}
              </div>
            </Row>
          )))}
      </Section>

      <Section {...sectionProps('food-orders', 'Meal-plan food orders')}>
        {rows('food-orders').length === 0 ? <Empty>No meal-plan orders.</Empty> : rows('food-orders').map((o) => (
          <Row key={o.id} actions={adminOv.actions('food-orders', o)}>
            <div className="font-medium flex items-center gap-2 flex-wrap">
              {fmtDate(o.meal_date)} · <span className="capitalize">{o.meal_type}</span>
              <Badge variant="outline" className="text-[10px] capitalize">{o.status}</Badge>
              {o.billed && <Badge className="text-[10px] bg-green-100 text-green-800">Billed</Badge>}
              <span className="text-gray-600 font-normal">₹{Number(o.price || 0).toFixed(2)}</span>
            </div>
            {(o.diet_preference || o.notes) && (
              <div className="text-gray-600">{[o.diet_preference, o.notes].filter(Boolean).join(' · ')}</div>
            )}
            {o.status === 'cancelled' && o.cancelled_reason && <div className="text-gray-500">Cancelled: {o.cancelled_reason}</div>}
          </Row>
        ))}
      </Section>

      {adminOv.dialog}
    </div>
  );
};

export default AdmissionRecordsPanel;
