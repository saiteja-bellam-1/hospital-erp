import React, { useEffect, useState } from 'react';
import axios from 'axios';
import { Plus, Trash2 } from 'lucide-react';
import { Button } from '../ui/button';
import { Input } from '../ui/input';
import { Label } from '../ui/label';
import { useToast } from '../../hooks/use-toast';
import {
  AdminReasonDialog, AdminRowActions, adminOverrideDelete, adminOverrideUpdate,
  overrideErrorMessage, useIsOverrideAdmin,
} from '../admin/AdminOverride';

/**
 * Billing-specific admin override dialogs (Super Admin / Hospital Admin).
 * Backend: /api/admin-override/billing/* (backend/app/routes/admin_override_billing.py).
 * Every dialog sends only the fields that changed, plus the mandatory reason.
 */

export const AO_BILLING = '/api/admin-override/billing';

const money = (n) => `₹${Number(n || 0).toLocaleString('en-IN', { minimumFractionDigits: 2, maximumFractionDigits: 2 })}`;
const dayOf = (iso) => (iso ? String(iso).slice(0, 10) : '');
const num = (v) => (v === '' || v === null || v === undefined ? null : Number(v));

const PAYMENT_METHODS = ['cash', 'card', 'upi', 'cheque', 'online', 'bank_transfer', 'insurance'];

/** Row id prefix on /api/hospital/billing → which override entity it maps to. */
export const adminTargetForRow = (row) => {
  const id = String(row?.id || '');
  if (!row?.bill_id) return null;
  if (/^(CU|DC|PHY|CONS)-/.test(id)) return { kind: 'bill', id: row.bill_id };
  if (id.startsWith('APT-')) return { kind: 'appointment', id: row.bill_id };
  if (id.startsWith('CAN-')) return { kind: 'canteen', id: row.bill_id };
  return null;
};

export const adminDeleteUrlForRow = (row) => {
  const t = adminTargetForRow(row);
  if (!t) return null;
  if (t.kind === 'bill') return `${AO_BILLING}/bills/${t.id}`;
  if (t.kind === 'appointment') return `${AO_BILLING}/appointment-bills/${t.id}`;
  return `${AO_BILLING}/canteen-sales/${t.id}`;
};

/* ------------------------------------------------------------------ */
/* Payment edit / delete (bill payments, refunds, service-ledger rows) */
/* ------------------------------------------------------------------ */

/**
 * target: { mode: 'edit'|'delete', kind: 'bill'|'service', payment: {id, amount, payment_method, payment_date, reference} }
 * amount is signed (refunds negative).
 */
export const AdminPaymentDialog = ({ target, onClose, onDone }) => {
  const { toast } = useToast();
  const p = target?.payment;
  const [form, setForm] = useState({ amount: '', method: 'cash', date: '', reference: '' });

  useEffect(() => {
    if (!p) return;
    setForm({
      amount: String(Math.abs(Number(p.amount || 0))),
      method: (p.payment_method || 'cash').toLowerCase(),
      date: dayOf(p.payment_date),
      reference: p.reference || '',
    });
  }, [p]);

  if (!target) return null;
  const base = target.kind === 'service' ? `${AO_BILLING}/service-payments` : `${AO_BILLING}/payments`;
  const url = `${base}/${p.id}`;
  const isRefund = Number(p.amount || 0) < 0;

  const confirm = async (reason) => {
    if (target.mode === 'delete') {
      await adminOverrideDelete(url, reason);
      toast({ title: isRefund ? 'Refund deleted' : 'Payment deleted' });
    } else {
      const payload = {};
      const amt = num(form.amount);
      if (amt !== null && Math.abs(amt - Math.abs(Number(p.amount || 0))) > 0.004) {
        // Bill payments take a magnitude (sign kept server-side); service rows are signed.
        payload.amount = target.kind === 'service' && isRefund ? -amt : amt;
      }
      if (form.method && form.method !== (p.payment_method || 'cash').toLowerCase()) payload.payment_method = form.method;
      if (form.date && form.date !== dayOf(p.payment_date)) payload.payment_date = form.date;
      if ((form.reference || '') !== (p.reference || '')) {
        payload[target.kind === 'service' ? 'reference' : 'transaction_reference'] = form.reference;
      }
      if (!Object.keys(payload).length) throw new Error('Nothing changed');
      await adminOverrideUpdate(url, reason, payload);
      toast({ title: isRefund ? 'Refund updated' : 'Payment updated' });
    }
    onDone?.();
    onClose?.();
  };

  return (
    <AdminReasonDialog
      open={!!target}
      mode={target.mode}
      title={target.mode === 'delete' ? `Delete ${isRefund ? 'refund' : 'payment'}` : `Edit ${isRefund ? 'refund' : 'payment'}`}
      description={target.mode === 'delete'
        ? `Permanently removes ${money(Math.abs(p.amount))}${!isRefund && target.kind === 'bill' ? ' and any refunds against it' : ''}. Bill balance, status and day-wise collections are recalculated.`
        : 'Bill balance, status and day-wise collections are recalculated.'}
      onCancel={onClose}
      onConfirm={confirm}
    >
      {target.mode === 'edit' && (
        <div className="grid grid-cols-2 gap-3">
          <div>
            <Label>Amount{isRefund ? ' (refund)' : ''}</Label>
            <Input type="number" min="0" step="0.01" value={form.amount}
              onChange={(e) => setForm({ ...form, amount: e.target.value })} />
          </div>
          <div>
            <Label>Method</Label>
            <select className="h-9 w-full rounded-md border border-input bg-white px-2 text-sm"
              value={form.method} onChange={(e) => setForm({ ...form, method: e.target.value })}>
              {Array.from(new Set([...PAYMENT_METHODS, form.method])).map((m) => (
                <option key={m} value={m}>{m.replace('_', ' ')}</option>
              ))}
            </select>
          </div>
          <div>
            <Label>Date received</Label>
            <Input type="date" value={form.date} onChange={(e) => setForm({ ...form, date: e.target.value })} />
          </div>
          <div>
            <Label>Reference</Label>
            <Input value={form.reference} onChange={(e) => setForm({ ...form, reference: e.target.value })} />
          </div>
        </div>
      )}
    </AdminReasonDialog>
  );
};

/* ------------------------------------------------------------------ */
/* Bill edit: items, discount, tax, date, notes                        */
/* ------------------------------------------------------------------ */

export const AdminBillEditDialog = ({ billId, onClose, onDone }) => {
  const { toast } = useToast();
  const [orig, setOrig] = useState(null);
  const [items, setItems] = useState([]);
  const [discount, setDiscount] = useState({ kind: 'amount', value: '' });
  const [tax, setTax] = useState({ kind: 'amount', value: '' });
  const [billDate, setBillDate] = useState('');
  const [notes, setNotes] = useState('');
  const [loadError, setLoadError] = useState('');

  useEffect(() => {
    if (!billId) return;
    setOrig(null);
    setLoadError('');
    axios.get(`/api/hospital/billing/bills/${billId}`)
      .then((res) => {
        const d = res.data;
        setOrig(d);
        setItems((d.items || []).map((it) => ({
          id: it.id, item_type: it.item_type, item_name: it.item_name, item_code: it.item_code,
          quantity: String(it.quantity), unit_price: String(it.unit_price),
        })));
        setDiscount({ kind: 'amount', value: String(d.discount_amount || 0) });
        setTax({ kind: 'amount', value: String(d.tax_amount || 0) });
        setBillDate(dayOf(d.bill_date));
        setNotes(d.notes || '');
      })
      .catch((err) => setLoadError(overrideErrorMessage(err, 'Could not load bill')));
  }, [billId]);

  if (!billId) return null;

  const subtotal = items.reduce((s, it) => s + (Number(it.quantity) || 0) * (Number(it.unit_price) || 0), 0);
  const discAmt = discount.kind === 'percent' ? subtotal * (Number(discount.value) || 0) / 100 : (Number(discount.value) || 0);
  const taxAmt = tax.kind === 'percent' ? (subtotal - discAmt) * (Number(tax.value) || 0) / 100 : (Number(tax.value) || 0);
  const total = subtotal - discAmt + taxAmt;

  const itemsChanged = () => {
    if (!orig) return false;
    const a = (orig.items || []).map((it) => [it.id, it.item_name, Number(it.quantity), Number(it.unit_price)]);
    const b = items.map((it) => [it.id || null, it.item_name, Number(it.quantity), Number(it.unit_price)]);
    return JSON.stringify(a) !== JSON.stringify(b);
  };

  const confirm = async (reason) => {
    const payload = {};
    if (itemsChanged()) {
      if (!items.length) throw new Error('Keep at least one line item');
      payload.items = items.map((it) => ({
        ...(it.id ? { id: it.id } : {}),
        item_type: it.item_type || undefined,
        item_name: (it.item_name || '').trim(),
        item_code: it.item_code || undefined,
        quantity: Number(it.quantity),
        unit_price: Number(it.unit_price),
      }));
    }
    if (discount.kind === 'percent') payload.discount_percentage = Number(discount.value) || 0;
    else if (Math.abs((Number(discount.value) || 0) - Number(orig.discount_amount || 0)) > 0.004) {
      payload.discount_amount = Number(discount.value) || 0;
    }
    if (tax.kind === 'percent') payload.tax_percentage = Number(tax.value) || 0;
    else if (Math.abs((Number(tax.value) || 0) - Number(orig.tax_amount || 0)) > 0.004) {
      payload.tax_amount = Number(tax.value) || 0;
    }
    if (billDate && billDate !== dayOf(orig.bill_date)) payload.bill_date = billDate;
    if ((notes || '') !== (orig.notes || '')) payload.notes = notes;
    if (!Object.keys(payload).length) throw new Error('Nothing changed');
    await adminOverrideUpdate(`${AO_BILLING}/bills/${billId}`, reason, payload);
    toast({ title: 'Bill updated', description: 'Totals and payment status recalculated.' });
    onDone?.();
    onClose?.();
  };

  const setItem = (idx, patch) => setItems(items.map((it, i) => (i === idx ? { ...it, ...patch } : it)));

  return (
    <AdminReasonDialog
      open={!!billId}
      mode="edit"
      maxWidth="max-w-2xl"
      title={`Edit bill ${orig?.bill_number || ''}`}
      description="Admin edit — paid, cancelled and finalised bills included. Subtotal, discount, tax, total, paid, balance and status are recalculated."
      onCancel={onClose}
      onConfirm={confirm}
    >
      {loadError && <p className="text-sm text-red-600">{loadError}</p>}
      {!orig && !loadError && <p className="text-sm text-gray-500">Loading…</p>}
      {orig && (
        <>
          <div className="space-y-2">
            <Label>Line items</Label>
            {items.map((it, idx) => (
              <div key={it.id || `new-${idx}`} className="grid grid-cols-12 gap-2 items-center">
                <Input className="col-span-6" value={it.item_name} placeholder="Item"
                  onChange={(e) => setItem(idx, { item_name: e.target.value })} />
                <Input className="col-span-2" type="number" min="0" step="0.01" value={it.quantity}
                  onChange={(e) => setItem(idx, { quantity: e.target.value })} />
                <Input className="col-span-3" type="number" min="0" step="0.01" value={it.unit_price}
                  onChange={(e) => setItem(idx, { unit_price: e.target.value })} />
                <Button type="button" variant="ghost" size="sm" className="col-span-1 text-red-600"
                  disabled={items.length === 1}
                  onClick={() => setItems(items.filter((_, i) => i !== idx))}>
                  <Trash2 className="h-3.5 w-3.5" />
                </Button>
              </div>
            ))}
            <Button type="button" variant="outline" size="sm"
              onClick={() => setItems([...items, { item_name: '', quantity: '1', unit_price: '0' }])}>
              <Plus className="h-3.5 w-3.5 mr-1" /> Add line
            </Button>
          </div>
          <div className="grid grid-cols-2 gap-3">
            {[['Discount', discount, setDiscount], ['Tax', tax, setTax]].map(([label, val, set]) => (
              <div key={label}>
                <Label>{label}</Label>
                <div className="flex gap-2">
                  <select className="h-9 rounded-md border border-input bg-white px-2 text-sm"
                    value={val.kind} onChange={(e) => set({ ...val, kind: e.target.value })}>
                    <option value="amount">₹</option>
                    <option value="percent">%</option>
                  </select>
                  <Input type="number" min="0" step="0.01" value={val.value}
                    onChange={(e) => set({ ...val, value: e.target.value })} />
                </div>
              </div>
            ))}
            <div>
              <Label>Bill date</Label>
              <Input type="date" value={billDate} onChange={(e) => setBillDate(e.target.value)} />
            </div>
            <div>
              <Label>Notes</Label>
              <Input value={notes} onChange={(e) => setNotes(e.target.value)} />
            </div>
          </div>
          <div className="rounded bg-gray-50 p-3 text-sm space-y-1">
            <div className="flex justify-between"><span>Subtotal</span><span>{money(subtotal)}</span></div>
            <div className="flex justify-between text-green-700"><span>Discount</span><span>-{money(discAmt)}</span></div>
            <div className="flex justify-between"><span>Tax</span><span>{money(taxAmt)}</span></div>
            <div className="flex justify-between font-semibold border-t pt-1"><span>New total</span><span>{money(total)}</span></div>
            <div className="flex justify-between text-xs text-gray-500"><span>Already received</span><span>{money(orig.amount_paid)}</span></div>
          </div>
        </>
      )}
    </AdminReasonDialog>
  );
};

/* ------------------------------------------------------------------ */
/* OPD consultation (appointment) bill edit                            */
/* ------------------------------------------------------------------ */

export const AdminAppointmentBillDialog = ({ appointmentId, onClose, onDone }) => {
  const { toast } = useToast();
  const [orig, setOrig] = useState(null);
  const [form, setForm] = useState({ consultation_fee: '', registration_fee: '', discount_amount: '' });

  useEffect(() => {
    if (!appointmentId) return;
    setOrig(null);
    axios.get(`/api/hospital/billing/consultation/${appointmentId}`).then((res) => {
      setOrig(res.data);
      setForm({
        consultation_fee: String(res.data.consultation_fee ?? 0),
        registration_fee: String(res.data.registration_fee ?? 0),
        discount_amount: String(res.data.discount_amount ?? 0),
      });
    }).catch(() => setOrig({}));
  }, [appointmentId]);

  if (!appointmentId) return null;

  const confirm = async (reason) => {
    const payload = {};
    ['consultation_fee', 'registration_fee', 'discount_amount'].forEach((k) => {
      const v = num(form[k]);
      if (v !== null && Math.abs(v - Number(orig?.[k] || 0)) > 0.004) payload[k] = v;
    });
    if (!Object.keys(payload).length) throw new Error('Nothing changed');
    await adminOverrideUpdate(`${AO_BILLING}/appointment-bills/${appointmentId}`, reason, payload);
    toast({ title: 'Consultation bill updated' });
    onDone?.();
    onClose?.();
  };

  return (
    <AdminReasonDialog
      open={!!appointmentId}
      mode="edit"
      title={`Edit consultation bill ${orig?.reference || ''}`}
      description="Admin edit — works on paid, cancelled or consolidated consultations. Balance and status are recalculated."
      onCancel={onClose}
      onConfirm={confirm}
    >
      <div className="grid grid-cols-3 gap-3">
        {[['consultation_fee', 'Consultation fee'], ['registration_fee', 'Registration fee'], ['discount_amount', 'Discount']].map(([k, label]) => (
          <div key={k}>
            <Label>{label}</Label>
            <Input type="number" min="0" step="0.01" value={form[k]}
              onChange={(e) => setForm({ ...form, [k]: e.target.value })} />
          </div>
        ))}
      </div>
    </AdminReasonDialog>
  );
};

/* ------------------------------------------------------------------ */
/* Credit notes on a bill                                              */
/* ------------------------------------------------------------------ */

export const AdminCreditNotesPanel = ({ billId, onChanged }) => {
  const isAdmin = useIsOverrideAdmin();
  const { toast } = useToast();
  const [rows, setRows] = useState([]);
  const [target, setTarget] = useState(null);
  const [items, setItems] = useState([]);

  const load = async () => {
    if (!billId || !isAdmin) return;
    try {
      const res = await axios.get(`${AO_BILLING}/bills/${billId}/credit-notes`);
      setRows(res.data || []);
    } catch (_) {
      setRows([]);
    }
  };

  useEffect(() => {
    load();
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [billId, isAdmin]);

  if (!isAdmin || !rows.length) return null;

  const openEdit = (cn) => {
    setItems((cn.items || []).map((it) => ({
      item_name: it.item_name, quantity: String(it.quantity), unit_price: String(it.unit_price),
    })));
    setTarget({ mode: 'edit', cn });
  };

  const confirm = async (reason) => {
    const url = `${AO_BILLING}/credit-notes/${target.cn.id}`;
    if (target.mode === 'delete') {
      await adminOverrideDelete(url, reason);
      toast({ title: 'Credit note deleted', description: 'Its credit was removed from the bill.' });
    } else {
      const payload = {
        items: items.map((it) => ({
          item_name: (it.item_name || '').trim(), quantity: Number(it.quantity), unit_price: Number(it.unit_price),
        })),
      };
      await adminOverrideUpdate(url, reason, payload);
      toast({ title: 'Credit note updated' });
    }
    setTarget(null);
    await load();
    onChanged?.();
  };

  return (
    <div>
      <Label className="text-sm font-medium text-gray-500 mb-2 block">Credit Notes</Label>
      <div className="space-y-2">
        {rows.map((cn) => (
          <div key={cn.id} className="flex items-center justify-between rounded bg-purple-50 p-2.5 text-sm">
            <div>
              <span className="font-mono text-xs text-gray-600">{cn.bill_number}</span>
              <span className="ml-2 text-xs text-gray-500">{(cn.items || []).map((i) => i.item_name).join(', ')}</span>
            </div>
            <div className="flex items-center gap-2">
              <span className="font-semibold text-purple-700">-{money(cn.amount)}</span>
              <AdminRowActions onEdit={() => openEdit(cn)} onDelete={() => setTarget({ mode: 'delete', cn })} />
            </div>
          </div>
        ))}
      </div>
      <AdminReasonDialog
        open={!!target}
        mode={target?.mode}
        title={target?.mode === 'delete' ? `Delete credit note ${target?.cn?.bill_number}` : `Edit credit note ${target?.cn?.bill_number || ''}`}
        description={target?.mode === 'delete'
          ? 'Permanently deletes the credit note and restores the original bill balance.'
          : 'The credit on the original bill follows the new total.'}
        onCancel={() => setTarget(null)}
        onConfirm={confirm}
      >
        {target?.mode === 'edit' && (
          <div className="space-y-2">
            {items.map((it, idx) => (
              <div key={idx} className="grid grid-cols-12 gap-2">
                <Input className="col-span-6" value={it.item_name}
                  onChange={(e) => setItems(items.map((x, i) => (i === idx ? { ...x, item_name: e.target.value } : x)))} />
                <Input className="col-span-2" type="number" min="0" value={it.quantity}
                  onChange={(e) => setItems(items.map((x, i) => (i === idx ? { ...x, quantity: e.target.value } : x)))} />
                <Input className="col-span-3" type="number" min="0" step="0.01" value={it.unit_price}
                  onChange={(e) => setItems(items.map((x, i) => (i === idx ? { ...x, unit_price: e.target.value } : x)))} />
                <Button type="button" variant="ghost" size="sm" className="col-span-1 text-red-600"
                  disabled={items.length === 1} onClick={() => setItems(items.filter((_, i) => i !== idx))}>
                  <Trash2 className="h-3.5 w-3.5" />
                </Button>
              </div>
            ))}
            <Button type="button" variant="outline" size="sm"
              onClick={() => setItems([...items, { item_name: '', quantity: '1', unit_price: '' }])}>
              <Plus className="h-3.5 w-3.5 mr-1" /> Add line
            </Button>
          </div>
        )}
      </AdminReasonDialog>
    </div>
  );
};
