import React, { useCallback, useEffect, useMemo, useState } from 'react';
import axios from 'axios';
import { Loader2, Receipt } from 'lucide-react';
import { Button } from '../../../components/ui/button';
import { Input } from '../../../components/ui/input';
import { Label } from '../../../components/ui/label';
import { Textarea } from '../../../components/ui/textarea';
import {
  Dialog, DialogContent, DialogHeader, DialogTitle, DialogDescription,
} from '../../../components/ui/dialog';
import { useToast } from '../../../hooks/use-toast';
import {
  AdminReasonDialog, AdminRowActions, adminOverrideDelete, adminOverrideUpdate,
  overrideErrorMessage, useIsOverrideAdmin,
} from '../../../components/admin/AdminOverride';

/**
 * Lab admin overrides (super_admin / hospital_admin only).
 * Backend: /api/admin-override/lab/* (backend/app/routes/admin_override_lab.py).
 *
 *   const labAdmin = useLabAdminOverride(refresh);
 *   ...labAdmin.open('order', 'edit', order)
 *   {labAdmin.dialog}
 *
 * Kinds: order, package, report, bill, payment, partner, settlement.
 */

const BASE = '/api/admin-override/lab';

const PRIORITY = [['normal', 'Normal'], ['urgent', 'Urgent'], ['stat', 'STAT']];
const STATUS = [['ordered', 'Ordered'], ['collected', 'Collected'], ['processing', 'Processing'],
  ['completed', 'Completed'], ['cancelled', 'Cancelled']];
const METHODS = [['cash', 'Cash'], ['card', 'Card'], ['upi', 'UPI'], ['cheque', 'Cheque'],
  ['online', 'Online'], ['insurance', 'Insurance'], ['bank_transfer', 'Bank transfer']];
const ROLES = [['send_out', 'Send out'], ['receive_in', 'Receive in'], ['both', 'Both']];

const toLocalInput = (v) => {
  if (!v) return '';
  const d = new Date(v);
  if (Number.isNaN(d.getTime())) return '';
  const pad = (n) => String(n).padStart(2, '0');
  return `${d.getFullYear()}-${pad(d.getMonth() + 1)}-${pad(d.getDate())}T${pad(d.getHours())}:${pad(d.getMinutes())}`;
};

const sumAmounts = (orders) => Math.round(
  (orders || []).reduce((s, o) => s + (Number(o.amount) || 0) - (Number(o.discount_amount) || 0), 0) * 100,
) / 100;

/** Per-kind config: url(row), fields (edit), prefill(row), labels. */
const KINDS = {
  order: {
    label: 'lab order',
    url: (r) => `${BASE}/orders/${r.id}`,
    deleteText: 'Permanently deletes the order with its results and collected payments. The lab bill, any admission bill and day-wise collections are recalculated.',
    fields: [
      { key: 'amount', label: 'Price', type: 'number' },
      { key: 'discount_amount', label: 'Discount', type: 'number' },
      { key: 'priority', label: 'Priority', type: 'select', options: PRIORITY },
      { key: 'status', label: 'Status', type: 'select', options: STATUS },
      { key: 'referred_by', label: 'Referred by', type: 'text' },
      { key: 'sample_id', label: 'Sample ID', type: 'text' },
      { key: 'collection_date', label: 'Collected at', type: 'datetime' },
      { key: 'notes', label: 'Notes', type: 'textarea' },
    ],
  },
  package: {
    label: 'package booking',
    url: (r) => `${BASE}/package-bookings/${encodeURIComponent(r.package_booking_id)}`,
    deleteText: 'Permanently deletes every test in this package booking with results and payments. Collections are recalculated.',
    prefill: (r) => ({ total_amount: sumAmounts(r.orders), priority: r.orders?.[0]?.priority,
      referred_by: r.orders?.[0]?.referred_by, notes: r.orders?.[0]?.notes }),
    fields: [
      { key: 'total_amount', label: 'Package price (net)', type: 'number' },
      { key: 'priority', label: 'Priority', type: 'select', options: PRIORITY },
      { key: 'referred_by', label: 'Referred by', type: 'text' },
      { key: 'notes', label: 'Notes', type: 'textarea' },
    ],
  },
  report: {
    label: 'lab report',
    url: (r) => `${BASE}/reports/${r.report_id}`,
    deleteText: 'Deletes the report. The order goes back to "collected" so results can be entered again.',
    fields: [
      { key: 'interpretation', label: 'Interpretation', type: 'textarea' },
    ],
  },
  bill: {
    label: 'lab bill',
    url: (r) => `${BASE}/bills/${encodeURIComponent(r.lab_bill_group_id)}`,
    deleteText: 'Deletes the bill only: its payments are removed and the tests stay as unbilled, unpaid orders. Collections are recalculated.',
    fields: [
      { key: 'discount_amount', label: 'Bill discount (total; blank = keep)', type: 'number' },
      { key: 'referred_by', label: 'Referred by', type: 'text' },
      { key: 'lab_bill_number', label: 'Bill number', type: 'text' },
    ],
  },
  payment: {
    label: 'payment',
    url: (r) => `${BASE}/bill-payments/${r.id}`,
    deleteText: 'Deletes this receipt. The bill balance and day-wise collection are recalculated.',
    fields: [
      { key: 'amount', label: 'Amount', type: 'number' },
      { key: 'payment_method', label: 'Method', type: 'select', options: METHODS },
      { key: 'payment_date', label: 'Received at', type: 'datetime' },
      { key: 'reference', label: 'Reference', type: 'text' },
      { key: 'notes', label: 'Notes', type: 'textarea' },
    ],
  },
  partner: {
    label: 'partner lab',
    url: (r) => `${BASE}/partners/${r.id}`,
    deleteText: 'Permanently deletes the partner. Orders and tests that pointed at it keep their data but lose the partner link.',
    fields: [
      { key: 'name', label: 'Name', type: 'text' },
      { key: 'contact_person', label: 'Contact person', type: 'text' },
      { key: 'phone', label: 'Phone', type: 'text' },
      { key: 'email', label: 'Email', type: 'text' },
      { key: 'address', label: 'Address', type: 'textarea' },
      { key: 'partner_role', label: 'Role', type: 'select', options: ROLES },
      { key: 'is_active', label: 'Active', type: 'checkbox' },
      { key: 'notes', label: 'Notes', type: 'textarea' },
    ],
  },
  settlement: {
    label: 'partner settlement',
    url: (r) => `${BASE}/partner-settlements/${r.id}`,
    deleteText: 'Reverts this order to unsettled (clears the invoice reference and settlement date).',
    confirmDelete: 'Revert settlement',
    prefill: (r) => ({ partner_invoice_ref: r.partner_invoice_ref, partner_cost: r.partner_cost,
      amount: r.amount }),
    fields: [
      { key: 'partner_invoice_ref', label: 'Invoice reference', type: 'text' },
      { key: 'partner_cost', label: 'Partner cost', type: 'number' },
      { key: 'amount', label: 'Billed amount', type: 'number' },
    ],
  },
};

const normalise = (field, v) => {
  if (field.type === 'number') return v === '' || v === null || v === undefined ? null : Number(v);
  if (field.type === 'checkbox') return !!v;
  if (field.type === 'datetime') return v ? v : null;
  return v === undefined ? null : v;
};

const initialValues = (kind, row) => {
  const cfg = KINDS[kind];
  const base = cfg.prefill ? cfg.prefill(row) : row;
  const vals = {};
  cfg.fields.forEach((f) => {
    const v = base?.[f.key];
    if (f.type === 'datetime') vals[f.key] = toLocalInput(v);
    else if (f.type === 'checkbox') vals[f.key] = !!v;
    else vals[f.key] = v ?? '';
  });
  return vals;
};

const EditField = ({ field, value, onChange }) => {
  if (field.type === 'select') {
    return (
      <select
        className="w-full h-9 rounded-md border border-input bg-background px-2 text-sm"
        value={value ?? ''}
        onChange={(e) => onChange(e.target.value)}
      >
        <option value="">—</option>
        {field.options.map(([v, l]) => <option key={v} value={v}>{l}</option>)}
      </select>
    );
  }
  if (field.type === 'textarea') {
    return <Textarea rows={2} value={value ?? ''} onChange={(e) => onChange(e.target.value)} />;
  }
  if (field.type === 'checkbox') {
    return <input type="checkbox" checked={!!value} onChange={(e) => onChange(e.target.checked)} />;
  }
  return (
    <Input
      type={field.type === 'number' ? 'number' : field.type === 'datetime' ? 'datetime-local' : 'text'}
      step={field.type === 'number' ? '0.01' : undefined}
      value={value ?? ''}
      onChange={(e) => onChange(e.target.value)}
    />
  );
};

/** Hook returning `open(kind, mode, row)` and the dialog element to render once. */
export const useLabAdminOverride = (onDone) => {
  const { toast } = useToast();
  const [target, setTarget] = useState(null); // { kind, mode, row }
  const [values, setValues] = useState({});
  const [initial, setInitial] = useState({});
  const [results, setResults] = useState(null); // report edit: [{parameter_id, parameter_name, value, unit}]
  const [initialResults, setInitialResults] = useState(null);

  const open = useCallback((kind, mode, row) => {
    const init = mode === 'edit' ? initialValues(kind, row) : {};
    setValues(init);
    setInitial(init);
    setResults(null);
    setInitialResults(null);
    setTarget({ kind, mode, row });
  }, []);

  useEffect(() => {
    if (!target || target.kind !== 'report' || target.mode !== 'edit') return;
    let live = true;
    axios.get(`/api/lab/reports/${target.row.report_id}`).then((res) => {
      if (!live) return;
      const rows = (res.data?.results || []).map((r) => ({
        parameter_id: r.parameter_id, parameter_name: r.parameter_name, unit: r.unit, value: r.value ?? '',
      }));
      setResults(rows);
      setInitialResults(rows);
      const v = { interpretation: res.data?.interpretation || '' };
      setValues(v);
      setInitial(v);
    }).catch(() => setResults([]));
    return () => { live = false; };
  }, [target]);

  const close = () => setTarget(null);
  const cfg = target ? KINDS[target.kind] : null;

  const onConfirm = async (reason) => {
    const url = cfg.url(target.row);
    if (target.mode === 'delete') {
      await adminOverrideDelete(url, reason);
      toast({ title: `Deleted ${cfg.label}` });
    } else {
      const payload = {};
      cfg.fields.forEach((f) => {
        const a = normalise(f, values[f.key]);
        const b = normalise(f, initial[f.key]);
        if (a !== b) {
          payload[f.key] = f.type === 'datetime' && a ? new Date(a).toISOString() : a;
        }
      });
      if (results && initialResults
          && JSON.stringify(results) !== JSON.stringify(initialResults)) {
        payload.result_values = results.map((r) => ({ parameter_id: r.parameter_id, value: String(r.value ?? '') }));
      }
      if (Object.keys(payload).length === 0) {
        throw new Error('Nothing changed');
      }
      await adminOverrideUpdate(url, reason, payload);
      toast({ title: `Updated ${cfg.label}` });
    }
    close();
    onDone?.(target);
  };

  const dialog = target ? (
    <AdminReasonDialog
      open={!!target}
      mode={target.mode}
      title={`${target.mode === 'delete' ? (cfg.confirmDelete || 'Delete') : 'Edit'} ${cfg.label}`}
      description={target.mode === 'delete' ? cfg.deleteText : undefined}
      confirmLabel={target.mode === 'delete' ? cfg.confirmDelete : undefined}
      onCancel={close}
      onConfirm={onConfirm}
    >
      {target.mode === 'edit' && (
        <div className="grid grid-cols-2 gap-3">
          {cfg.fields.map((f) => (
            <div key={f.key} className={f.type === 'textarea' ? 'col-span-2 space-y-1' : 'space-y-1'}>
              <Label>{f.label}</Label>
              <EditField
                field={f}
                value={values[f.key]}
                onChange={(v) => setValues((s) => ({ ...s, [f.key]: v }))}
              />
            </div>
          ))}
          {target.kind === 'report' && (
            <div className="col-span-2 space-y-2">
              <Label>Results</Label>
              {results === null && <Loader2 className="h-4 w-4 animate-spin" />}
              {results && results.map((r, i) => (
                <div key={r.parameter_id ?? i} className="flex items-center gap-2">
                  <span className="text-sm w-1/2 truncate">{r.parameter_name}{r.unit ? ` (${r.unit})` : ''}</span>
                  <Input
                    className="h-8"
                    value={r.value}
                    onChange={(e) => setResults((rows) => rows.map((x, j) => (j === i ? { ...x, value: e.target.value } : x)))}
                  />
                </div>
              ))}
            </div>
          )}
        </div>
      )}
    </AdminReasonDialog>
  ) : null;

  return { open, dialog };
};

/** Admin edit/delete buttons for one order (and its report, if any). */
export const LabOrderAdminActions = ({ order, open }) => {
  const isAdmin = useIsOverrideAdmin();
  if (!isAdmin || !order) return null;
  return (
    <span className="inline-flex items-center gap-1">
      <AdminRowActions
        editLabel="Edit order"
        deleteLabel="Delete order"
        onEdit={() => open('order', 'edit', order)}
        onDelete={() => open('order', 'delete', order)}
      />
      {order.has_report && order.report_id && (
        <AdminRowActions
          editLabel="Edit report"
          deleteLabel="Delete report"
          className="border-l pl-1"
          onEdit={() => open('report', 'edit', order)}
          onDelete={() => open('report', 'delete', order)}
        />
      )}
    </span>
  );
};

/** Bill-level admin dialog: edit/delete the bill and each payment on it. */
export const LabBillAdminDialog = ({ groupId, onClose, onChanged }) => {
  const [data, setData] = useState(null);
  const [error, setError] = useState('');
  const load = useCallback(async () => {
    if (!groupId) return;
    try {
      setError('');
      const res = await axios.get(`/api/lab/bills/${encodeURIComponent(groupId)}/payments`);
      setData(res.data);
    } catch (err) {
      setData(null);
      setError(overrideErrorMessage(err, 'Failed to load bill'));
    }
  }, [groupId]);
  useEffect(() => { load(); }, [load]);

  const admin = useLabAdminOverride((t) => {
    onChanged?.();
    if (t.kind === 'bill' && t.mode === 'delete') onClose?.();
    else load();
  });
  const billRow = useMemo(() => (data ? {
    lab_bill_group_id: groupId,
    lab_bill_number: data.bill_number,
    discount_amount: '',
  } : null), [data, groupId]);

  return (
    <>
      <Dialog open={!!groupId} onOpenChange={(v) => { if (!v) onClose?.(); }}>
        <DialogContent className="max-w-lg">
          <DialogHeader>
            <DialogTitle className="flex items-center gap-2">
              <Receipt className="h-4 w-4" /> Lab bill {data?.bill_number || ''}
            </DialogTitle>
            <DialogDescription>Admin: edit or delete the bill and its payments.</DialogDescription>
          </DialogHeader>
          {error && <p className="text-sm text-red-600">{error}</p>}
          {!data && !error && <Loader2 className="h-4 w-4 animate-spin" />}
          {data && (
            <div className="space-y-3 text-sm">
              <div className="grid grid-cols-3 gap-2">
                <div><p className="text-gray-500 text-xs">Total</p><p className="font-semibold">₹{data.total_amount}</p></div>
                <div><p className="text-gray-500 text-xs">Paid</p><p className="font-semibold">₹{data.amount_paid}</p></div>
                <div><p className="text-gray-500 text-xs">Balance</p><p className="font-semibold">₹{data.balance_due}</p></div>
              </div>
              <div className="flex items-center justify-between border-t pt-2">
                <span className="font-medium">Bill</span>
                <AdminRowActions
                  editLabel="Edit bill"
                  deleteLabel="Delete bill"
                  onEdit={() => admin.open('bill', 'edit', billRow)}
                  onDelete={() => admin.open('bill', 'delete', billRow)}
                />
              </div>
              <div className="border-t pt-2 space-y-1">
                <p className="font-medium">Payments</p>
                {data.payments.length === 0 && <p className="text-gray-500 text-xs">No payments recorded</p>}
                {data.payments.map((p) => (
                  <div key={p.id} className="flex items-center justify-between rounded border px-2 py-1">
                    <span>
                      ₹{p.amount} · {p.payment_method}
                      {p.payment_date ? ` · ${new Date(p.payment_date).toLocaleString()}` : ''}
                      {p.reference ? ` · ${p.reference}` : ''}
                    </span>
                    <AdminRowActions
                      onEdit={() => admin.open('payment', 'edit', p)}
                      onDelete={() => admin.open('payment', 'delete', p)}
                    />
                  </div>
                ))}
              </div>
            </div>
          )}
          <div className="flex justify-end">
            <Button variant="outline" onClick={onClose}>Close</Button>
          </div>
        </DialogContent>
      </Dialog>
      {admin.dialog}
    </>
  );
};
