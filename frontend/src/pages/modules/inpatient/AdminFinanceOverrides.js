import React, { useCallback, useEffect, useMemo, useState } from 'react';
import axios from 'axios';
import { Loader2 } from 'lucide-react';
import { Input } from '../../../components/ui/input';
import { Label } from '../../../components/ui/label';
import { Textarea } from '../../../components/ui/textarea';
import { useToast } from '../../../hooks/use-toast';
import {
  AdminReasonDialog,
  AdminRowActions,
  adminOverrideDelete,
  adminOverrideUpdate,
  overrideErrorMessage,
} from '../../../components/admin/AdminOverride';

/**
 * Super Admin / Hospital Admin edit + hard-delete for inpatient money records.
 * Backend: /api/admin-override/inpatient/* (admin_override_inpatient_finance.py).
 *
 *   const { openOverride, overrideDialog } = useFinanceOverride({ onDone: refresh });
 *   <AdminRowActions onEdit={() => openOverride('deposit', 'edit', row)}
 *                    onDelete={() => openOverride('deposit', 'delete', row)} />
 *   {overrideDialog}
 *
 * Kinds: deposit (refund rows are routed automatically), refund, bill, payment,
 * ancillary, scheme_approval, split, preauth, expansion, package.
 * Edits send only the fields that changed.
 */

const BASE = '/api/admin-override/inpatient';
const PAY_METHODS = ['cash', 'card', 'upi', 'cheque', 'online', 'bank_transfer'];
const opts = (list) => list.map((v) => ({ value: v, label: v.replace(/_/g, ' ') }));

const KINDS = {
  deposit: {
    label: 'deposit',
    path: 'deposits',
    deleteText: 'This permanently deletes the deposit. Bill balances and the day-wise collection are recalculated.',
    fields: [
      { name: 'amount', label: 'Amount (₹)', type: 'number' },
      { name: 'payment_method', label: 'Method', type: 'select', options: opts(PAY_METHODS) },
      { name: 'deposit_type', label: 'Type', type: 'select', options: opts(['initial', 'topup']) },
      { name: 'reference_number', label: 'Reference / Txn ID', type: 'text' },
      { name: 'received_at', label: 'Received at', type: 'datetime' },
      { name: 'notes', label: 'Notes', type: 'textarea' },
    ],
  },
  refund: {
    label: 'refund',
    path: 'refunds',
    deleteText: 'This permanently deletes the refund. Balances and the day-wise collection are recalculated.',
    fields: [
      { name: 'amount', label: 'Refund amount (₹)', type: 'number' },
      { name: 'payment_method', label: 'Method', type: 'select', options: opts(PAY_METHODS) },
      { name: 'reference_number', label: 'Reference / Txn ID', type: 'text' },
      { name: 'received_at', label: 'Refunded at', type: 'datetime' },
      { name: 'notes', label: 'Notes', type: 'textarea' },
    ],
  },
  payment: {
    label: 'payment',
    path: 'bill-payments',
    deleteText: 'This permanently deletes the payment (and its reversals). A linked bill split goes back to pending.',
    fields: [
      { name: 'amount_paid', label: 'Amount (₹)', type: 'number' },
      { name: 'payment_method_name', label: 'Method', type: 'text' },
      { name: 'payment_date', label: 'Payment date', type: 'datetime' },
      { name: 'transaction_reference', label: 'Reference', type: 'text' },
      { name: 'notes', label: 'Notes', type: 'textarea' },
    ],
  },
  ancillary: {
    label: 'service charge',
    path: 'ancillary-charges',
    deleteText: 'This permanently deletes the charge. If it is on a bill, the bill line is removed and the bill recalculated.',
    fields: [
      { name: 'quantity', label: 'Quantity', type: 'number' },
      { name: 'unit_price', label: 'Rate (₹)', type: 'number' },
      { name: 'charged_at', label: 'Charged at', type: 'datetime' },
      { name: 'notes', label: 'Notes', type: 'textarea' },
    ],
  },
  scheme_approval: {
    label: 'scheme approval',
    path: 'scheme-approvals',
    deleteText: 'This permanently deletes the approval. Payer share, the final bill and the insurer receivable are recalculated.',
    fields: [
      { name: 'amount', label: 'Approved amount (₹)', type: 'number' },
      { name: 'approval_reference', label: 'Reference', type: 'text' },
      { name: 'status', label: 'Status', type: 'select', options: opts(['approved', 'voided']) },
      { name: 'notes', label: 'Notes', type: 'textarea' },
    ],
  },
  split: {
    label: 'bill split',
    path: 'bill-splits',
    deleteText: 'This permanently deletes the split and any payment it posted.',
    fields: [
      { name: 'payer_name', label: 'Payer name', type: 'text' },
      { name: 'amount', label: 'Amount (₹)', type: 'number' },
      { name: 'payment_reference', label: 'Payment reference', type: 'text' },
      { name: 'payment_date', label: 'Payment date', type: 'datetime' },
      { name: 'notes', label: 'Notes', type: 'textarea' },
    ],
  },
  preauth: {
    label: 'pre-authorisation',
    path: 'preauth',
    deleteText: 'This permanently deletes the pre-authorisation and all its expansion requests.',
    fields: [
      { name: 'insurance_provider', label: 'Insurance provider', type: 'text' },
      { name: 'policy_number', label: 'Policy number', type: 'text' },
      { name: 'requested_amount', label: 'Requested (₹)', type: 'number' },
      { name: 'approved_amount', label: 'Approved (₹)', type: 'number' },
      {
        name: 'status', label: 'Status', type: 'select',
        options: opts(['requested', 'approved', 'rejected', 'expansion_requested', 'expanded', 'expired']),
      },
      { name: 'validity_days', label: 'Validity (days)', type: 'number' },
      { name: 'approval_reference', label: 'Approval reference', type: 'text' },
      { name: 'notes', label: 'Notes', type: 'textarea' },
    ],
  },
  expansion: {
    label: 'expansion request',
    path: 'preauth-expansions',
    deleteText: 'This permanently deletes the expansion request. The pre-auth approved amount is adjusted.',
    fields: [
      { name: 'requested_amount', label: 'Requested (₹)', type: 'number' },
      { name: 'approved_amount', label: 'Approved (₹)', type: 'number' },
      { name: 'status', label: 'Status', type: 'select', options: opts(['requested', 'approved', 'rejected']) },
      { name: 'reason_text', rowKey: 'reason', label: 'Request reason', type: 'textarea' },
    ],
  },
  package: {
    label: 'applied package',
    path: 'admission-packages',
    deleteText: 'This removes the package from the admission. The package fee line is removed from any bill and the bill recalculated.',
    fields: [
      { name: 'agreed_price', label: 'Agreed price (₹)', type: 'number' },
      { name: 'notes', label: 'Notes', type: 'textarea' },
    ],
  },
  bill: {
    label: 'bill',
    path: 'bills',
    deleteText: 'This permanently deletes the bill with its lines, payments, splits and insurer receivable. Charges on it become unbilled again.',
    fields: [],
  },
};

const toLocalInput = (v) => {
  if (!v) return '';
  const s = String(v);
  if (/^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}/.test(s) && !/[zZ]|[+-]\d{2}:\d{2}$/.test(s)) return s.slice(0, 16);
  const d = new Date(s);
  if (Number.isNaN(d.getTime())) return '';
  const pad = (n) => String(n).padStart(2, '0');
  return `${d.getFullYear()}-${pad(d.getMonth() + 1)}-${pad(d.getDate())}T${pad(d.getHours())}:${pad(d.getMinutes())}`;
};

const initialValue = (field, row) => {
  const raw = row?.[field.rowKey || field.name];
  if (field.type === 'datetime') return toLocalInput(raw);
  if (raw === null || raw === undefined) return '';
  return String(raw);
};

const fieldPayloadValue = (field, value) => {
  if (field.type === 'number') return value === '' ? null : parseFloat(value);
  if (field.type === 'datetime') return value ? `${value}:00` : null;
  if (field.type === 'select') return value || null;
  return value === '' ? null : value;
};

const FieldInput = ({ field, value, onChange }) => {
  if (field.type === 'select') {
    return (
      <select
        className="w-full h-9 border rounded-md px-2 text-sm bg-white"
        value={value}
        onChange={(e) => onChange(e.target.value)}
      >
        {field.options.map((o) => <option key={o.value} value={o.value}>{o.label}</option>)}
      </select>
    );
  }
  if (field.type === 'textarea') {
    return <Textarea rows={2} value={value} onChange={(e) => onChange(e.target.value)} />;
  }
  return (
    <Input
      type={field.type === 'number' ? 'number' : field.type === 'datetime' ? 'datetime-local' : 'text'}
      step={field.type === 'number' ? '0.01' : undefined}
      value={value}
      onChange={(e) => onChange(e.target.value)}
    />
  );
};

/** Bill editor: discount / tax / notes / date + line amounts + payments list. */
const BillEditor = ({ bill, state, setState, onOpenPayment }) => {
  if (state.loading) {
    return <div className="flex items-center gap-2 text-sm text-gray-500"><Loader2 className="h-4 w-4 animate-spin" /> Loading bill…</div>;
  }
  if (state.error) return <div className="text-sm text-red-600">{state.error}</div>;
  const setLine = (id, key, value) => setState((s) => ({
    ...s,
    lines: s.lines.map((l) => (l.id === id ? { ...l, [key]: value } : l)),
  }));
  const toggleRemove = (id) => setState((s) => ({
    ...s,
    removed: s.removed.includes(id) ? s.removed.filter((x) => x !== id) : [...s.removed, id],
  }));
  return (
    <div className="space-y-3">
      <div className="text-xs text-gray-600">
        {bill?.bill_number} · {bill?.bill_subtype} · current total ₹{Number(state.original?.total_amount || 0).toFixed(2)}
      </div>
      <div className="grid grid-cols-3 gap-2">
        <div>
          <Label className="text-xs">Discount (₹ flat)</Label>
          <Input type="number" step="0.01" value={state.discount_amount}
            onChange={(e) => setState((s) => ({ ...s, discount_amount: e.target.value }))} />
        </div>
        <div>
          <Label className="text-xs">Tax %</Label>
          <Input type="number" step="0.01" value={state.tax_percentage}
            onChange={(e) => setState((s) => ({ ...s, tax_percentage: e.target.value }))} />
        </div>
        <div>
          <Label className="text-xs">Bill date</Label>
          <Input type="datetime-local" value={state.bill_date}
            onChange={(e) => setState((s) => ({ ...s, bill_date: e.target.value }))} />
        </div>
      </div>
      <div>
        <Label className="text-xs">Notes</Label>
        <Textarea rows={2} value={state.notes} onChange={(e) => setState((s) => ({ ...s, notes: e.target.value }))} />
      </div>
      <div className="border rounded max-h-64 overflow-y-auto">
        <table className="w-full text-xs">
          <thead className="bg-gray-50 sticky top-0">
            <tr className="text-left">
              <th className="px-2 py-1">Item</th>
              <th className="px-2 py-1 w-16 text-right">Qty</th>
              <th className="px-2 py-1 w-24 text-right">Rate</th>
              <th className="px-2 py-1 w-24 text-right">Amount</th>
              <th className="px-2 py-1 w-14"></th>
            </tr>
          </thead>
          <tbody>
            {state.lines.map((l) => {
              const removed = state.removed.includes(l.id);
              return (
                <tr key={l.id} className={`border-t ${removed ? 'opacity-40 line-through' : ''}`}>
                  <td className="px-2 py-1">
                    <Input className="h-7 text-xs" value={l.item_name} disabled={removed}
                      onChange={(e) => setLine(l.id, 'item_name', e.target.value)} />
                  </td>
                  <td className="px-1 py-1">
                    <Input className="h-7 text-xs text-right" type="number" step="0.01" value={l.quantity} disabled={removed}
                      onChange={(e) => setLine(l.id, 'quantity', e.target.value)} />
                  </td>
                  <td className="px-1 py-1">
                    <Input className="h-7 text-xs text-right" type="number" step="0.01" value={l.unit_price} disabled={removed}
                      onChange={(e) => setLine(l.id, 'unit_price', e.target.value)} />
                  </td>
                  <td className="px-1 py-1">
                    <Input className="h-7 text-xs text-right" type="number" step="0.01" value={l.total_price} disabled={removed}
                      onChange={(e) => setLine(l.id, 'total_price', e.target.value)} />
                  </td>
                  <td className="px-1 py-1 text-center">
                    <button type="button" className="text-[11px] text-red-600 hover:underline" onClick={() => toggleRemove(l.id)}>
                      {removed ? 'Undo' : 'Remove'}
                    </button>
                  </td>
                </tr>
              );
            })}
          </tbody>
        </table>
      </div>
      <p className="text-[11px] text-gray-500">Totals, payer share and bill status are recalculated on save.</p>
      {state.payments?.length > 0 && (
        <div className="border rounded p-2">
          <p className="text-xs font-medium mb-1">Payments on this bill</p>
          {state.payments.map((p) => (
            <div key={p.id} className="flex items-center justify-between text-xs border-t first:border-0 py-1">
              <span>
                {p.payment_number} · {p.payment_method_name} · {p.payment_date ? new Date(p.payment_date).toLocaleString() : '—'}
              </span>
              <span className="flex items-center gap-1">
                <span className={Number(p.amount_paid) < 0 ? 'text-orange-700' : ''}>₹{Number(p.amount_paid || 0).toFixed(2)}</span>
                <AdminRowActions
                  onEdit={() => onOpenPayment('edit', p)}
                  onDelete={() => onOpenPayment('delete', p)}
                />
              </span>
            </div>
          ))}
        </div>
      )}
    </div>
  );
};

const emptyBillState = { loading: true, error: '', lines: [], removed: [], payments: [] };

export const FinanceOverrideDialog = ({ target, onClose, onDone, onOpen }) => {
  const { toast } = useToast();
  const kindKey = target
    ? (target.kind === 'deposit' && target.row?.deposit_type === 'refund' ? 'refund' : target.kind)
    : null;
  const kind = kindKey ? KINDS[kindKey] : null;
  const row = target?.row;
  const mode = target?.mode || 'edit';

  const initial = useMemo(() => {
    if (!kind) return {};
    return Object.fromEntries(kind.fields.map((f) => [f.name, initialValue(f, row)]));
  }, [kind, row]);
  const [form, setForm] = useState({});
  const [billState, setBillState] = useState(emptyBillState);

  useEffect(() => { setForm(initial); }, [initial]);

  useEffect(() => {
    if (!target || kindKey !== 'bill' || mode !== 'edit') return;
    let cancelled = false;
    setBillState(emptyBillState);
    axios.get(`/api/hospital/billing/bills/${row.id}`).then((res) => {
      if (cancelled) return;
      const b = res.data || {};
      const base = Number(b.subtotal || 0) - Number(b.discount_amount || 0);
      const taxPct = base > 0.009 && Number(b.tax_amount || 0) > 0 ? (Number(b.tax_amount) / base) * 100 : 0;
      const lines = (b.items || []).map((it) => ({
        id: it.id,
        item_name: it.item_name || '',
        quantity: String(it.quantity ?? ''),
        unit_price: String(it.unit_price ?? ''),
        total_price: String(it.total_price ?? ''),
      }));
      setBillState({
        loading: false,
        error: '',
        original: { ...b, lines, tax_percentage: String(Math.round(taxPct * 100) / 100) },
        discount_amount: String(b.discount_amount ?? 0),
        tax_percentage: String(Math.round(taxPct * 100) / 100),
        notes: b.notes || '',
        bill_date: toLocalInput(b.bill_date),
        lines,
        removed: [],
        payments: b.payments || [],
      });
    }).catch((err) => {
      if (!cancelled) setBillState({ ...emptyBillState, loading: false, error: overrideErrorMessage(err, 'Failed to load bill') });
    });
    return () => { cancelled = true; };
  }, [target, kindKey, mode, row]);

  const buildBillPayload = () => {
    const o = billState.original;
    if (!o) throw new Error('Bill not loaded');
    const payload = {};
    if (String(billState.discount_amount) !== String(o.discount_amount ?? 0)) {
      payload.discount_amount = parseFloat(billState.discount_amount) || 0;
    }
    if (String(billState.tax_percentage) !== String(o.tax_percentage)) {
      payload.tax_percentage = parseFloat(billState.tax_percentage) || 0;
    }
    if ((billState.notes || '') !== (o.notes || '')) payload.notes = billState.notes || null;
    if (billState.bill_date && billState.bill_date !== toLocalInput(o.bill_date)) payload.bill_date = `${billState.bill_date}:00`;
    const origById = Object.fromEntries(o.lines.map((l) => [l.id, l]));
    const items = [];
    billState.lines.forEach((l) => {
      if (billState.removed.includes(l.id)) return;
      const ol = origById[l.id] || {};
      const edit = { id: l.id };
      if (l.item_name !== ol.item_name) edit.item_name = l.item_name;
      ['quantity', 'unit_price', 'total_price'].forEach((k) => {
        if (String(l[k]) !== String(ol[k])) edit[k] = parseFloat(l[k]) || 0;
      });
      if (Object.keys(edit).length > 1) items.push(edit);
    });
    if (items.length) payload.items = items;
    if (billState.removed.length) payload.remove_item_ids = billState.removed;
    return payload;
  };

  const buildPayload = () => {
    if (kindKey === 'bill') return buildBillPayload();
    const payload = {};
    kind.fields.forEach((f) => {
      if (String(form[f.name] ?? '') !== String(initial[f.name] ?? '')) {
        payload[f.name] = fieldPayloadValue(f, form[f.name] ?? '');
      }
    });
    return payload;
  };

  const handleConfirm = async (reason) => {
    const url = `${BASE}/${kind.path}/${row.id}`;
    let res;
    if (mode === 'delete') {
      res = await adminOverrideDelete(url, reason);
    } else {
      const payload = buildPayload();
      if (Object.keys(payload).length === 0) throw new Error('No changes to save');
      res = await adminOverrideUpdate(url, reason, payload);
    }
    const warning = res?.data?.warning;
    toast({
      title: mode === 'delete' ? 'Deleted' : 'Updated',
      description: warning || `The ${kind.label} was ${mode === 'delete' ? 'deleted' : 'updated'}. Totals recalculated.`,
    });
    onClose?.();
    onDone?.(kindKey, mode, res?.data);
  };

  if (!target || !kind) return null;
  const title = `${mode === 'delete' ? 'Delete' : 'Edit'} ${kind.label}`;
  return (
    <AdminReasonDialog
      open={!!target}
      mode={mode}
      title={title}
      maxWidth={kindKey === 'bill' && mode === 'edit' ? 'max-w-3xl' : 'max-w-lg'}
      description={mode === 'delete' ? kind.deleteText : undefined}
      onCancel={onClose}
      onConfirm={handleConfirm}
    >
      {mode === 'edit' && kindKey === 'bill' && (
        <BillEditor
          bill={row}
          state={billState}
          setState={setBillState}
          onOpenPayment={(m, p) => onOpen?.('payment', m, p)}
        />
      )}
      {mode === 'edit' && kindKey !== 'bill' && (
        <div className="grid grid-cols-2 gap-2">
          {kind.fields.map((f) => (
            <div key={f.name} className={f.type === 'textarea' ? 'col-span-2' : ''}>
              <Label className="text-xs">{f.label}</Label>
              <FieldInput
                field={f}
                value={form[f.name] ?? ''}
                onChange={(v) => setForm((s) => ({ ...s, [f.name]: v }))}
              />
            </div>
          ))}
        </div>
      )}
    </AdminReasonDialog>
  );
};

/** Hook: one dialog per page; `openOverride(kind, 'edit'|'delete', row)`. */
export const useFinanceOverride = ({ onDone } = {}) => {
  const [target, setTarget] = useState(null);
  const openOverride = useCallback((kind, mode, row) => setTarget({ kind, mode, row }), []);
  const close = useCallback(() => setTarget(null), []);
  const overrideDialog = (
    <FinanceOverrideDialog target={target} onClose={close} onDone={onDone} onOpen={openOverride} />
  );
  return { openOverride, overrideDialog };
};

/** Edit/Delete icons for a money row (renders nothing for non-admins). */
export const FinanceRowActions = ({ kind, row, openOverride, className }) => (
  <AdminRowActions
    className={className}
    onEdit={() => openOverride(kind, 'edit', row)}
    onDelete={() => openOverride(kind, 'delete', row)}
  />
);
