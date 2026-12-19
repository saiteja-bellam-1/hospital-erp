import React, { Fragment, useCallback, useEffect, useState } from 'react';
import axios from 'axios';
import { Card, CardContent, CardHeader, CardTitle } from '../../../components/ui/card';
import { Button } from '../../../components/ui/button';
import { Badge } from '../../../components/ui/badge';
import { Input } from '../../../components/ui/input';
import { Label } from '../../../components/ui/label';
import { Textarea } from '../../../components/ui/textarea';
import {
  Select, SelectContent, SelectItem, SelectTrigger, SelectValue,
} from '../../../components/ui/select';
import {
  Dialog, DialogContent, DialogFooter, DialogHeader, DialogTitle,
} from '../../../components/ui/dialog';
import ActionKpiCard from '../../../components/dashboard/ActionKpiCard';
import { useToast } from '../../../hooks/use-toast';
import { formatInr } from './BillingReportControls';
import { localDateString } from '../../../utils/localDate';
import { Landmark, RefreshCw, Shield, Wallet } from 'lucide-react';
import {
  AdminReasonDialog, AdminRowActions, adminOverrideDelete, adminOverrideUpdate,
} from '../../../components/admin/AdminOverride';

const AO = '/api/admin-override/billing';

const METHODS = [
  { value: 'neft', label: 'NEFT' },
  { value: 'rtgs', label: 'RTGS' },
  { value: 'imps', label: 'IMPS' },
  { value: 'cheque', label: 'Cheque' },
  { value: 'upi', label: 'UPI' },
  { value: 'bank_transfer', label: 'Bank transfer' },
  { value: 'cash', label: 'Cash' },
  { value: 'other', label: 'Other' },
];

const STATUS_FILTERS = [
  { value: 'open', label: 'Awaiting payment' },
  { value: 'pending', label: 'Nothing received' },
  { value: 'partial', label: 'Part received' },
  { value: 'received', label: 'Fully received' },
  { value: 'all', label: 'All' },
];

function methodLabel(value) {
  return METHODS.find((m) => m.value === value)?.label || value || '—';
}

function errorMessage(err, fallback) {
  const detail = err?.response?.data?.detail;
  return typeof detail === 'string' ? detail : fallback;
}

function statusBadge(status) {
  if (status === 'received') return <Badge className="bg-green-100 text-green-800 hover:bg-green-100">Received</Badge>;
  if (status === 'partial') return <Badge className="bg-blue-100 text-blue-800 hover:bg-blue-100">Part received</Badge>;
  return <Badge className="bg-amber-100 text-amber-900 hover:bg-amber-100">Awaiting</Badge>;
}

const emptyForm = () => ({
  amount: '',
  payment_method: 'neft',
  payment_date: localDateString(),
  reference: '',
  notes: '',
});

export default function InsuranceReceivablesPage() {
  const { toast } = useToast();
  const [status, setStatus] = useState('open');
  const [q, setQ] = useState('');
  const [appliedQ, setAppliedQ] = useState('');
  const [dateFrom, setDateFrom] = useState('');
  const [dateTo, setDateTo] = useState('');
  const [data, setData] = useState(null);
  const [loading, setLoading] = useState(false);
  const [error, setError] = useState('');
  const [selected, setSelected] = useState(null);
  const [form, setForm] = useState(emptyForm);
  const [saving, setSaving] = useState(false);
  const [voidingId, setVoidingId] = useState(null);
  const [voidReason, setVoidReason] = useState('');
  // Admin override: { mode: 'edit'|'delete', kind: 'receipt'|'receivable', row }
  const [adminTarget, setAdminTarget] = useState(null);
  const [adminForm, setAdminForm] = useState({});

  const load = useCallback(async () => {
    setLoading(true);
    setError('');
    try {
      const params = { status, q: appliedQ };
      if (dateFrom) params.date_from = dateFrom;
      if (dateTo) params.date_to = dateTo;
      const res = await axios.get('/api/hospital/billing/insurance-receivables', { params });
      setData(res.data);
    } catch (err) {
      setData(null);
      setError(errorMessage(err, 'Could not load insurance receivables.'));
    } finally {
      setLoading(false);
    }
  }, [status, appliedQ, dateFrom, dateTo]);

  useEffect(() => { load(); }, [load]);

  const openAdmin = (mode, kind, row) => {
    setAdminForm(kind === 'receipt'
      ? {
        amount: String(row.amount ?? ''), payment_method: row.payment_method || 'neft',
        payment_date: row.payment_date || '', reference: row.reference || '', restore: false,
      }
      : {
        payer_name: row.payer_name || '', approval_reference: row.approval_reference || '',
        approved_amount: String(row.approved_amount ?? ''),
      });
    setAdminTarget({ mode, kind, row });
  };

  const confirmAdmin = async (reason) => {
    const { mode, kind, row } = adminTarget;
    const url = `${AO}/${kind === 'receipt' ? 'insurance-receipts' : 'insurance-receivables'}/${row.id}`;
    if (mode === 'delete') {
      await adminOverrideDelete(url, reason);
    } else {
      const payload = {};
      if (kind === 'receipt') {
        if (Number(adminForm.amount) !== Number(row.amount)) payload.amount = Number(adminForm.amount);
        if (adminForm.payment_method !== row.payment_method) payload.payment_method = adminForm.payment_method;
        if (adminForm.payment_date && adminForm.payment_date !== row.payment_date) payload.payment_date = adminForm.payment_date;
        if ((adminForm.reference || '') !== (row.reference || '')) payload.reference = adminForm.reference;
        if (adminForm.restore) payload.restore = true;
      } else {
        if (adminForm.payer_name !== row.payer_name) payload.payer_name = adminForm.payer_name;
        if ((adminForm.approval_reference || '') !== (row.approval_reference || '')) payload.approval_reference = adminForm.approval_reference;
        if (Number(adminForm.approved_amount) !== Number(row.approved_amount)) payload.approved_amount = Number(adminForm.approved_amount);
      }
      if (!Object.keys(payload).length) throw new Error('Nothing changed');
      await adminOverrideUpdate(url, reason, payload);
    }
    toast({
      title: `${kind === 'receipt' ? 'Receipt' : 'Receivable'} ${mode === 'delete' ? 'deleted' : 'updated'}`,
      description: kind === 'receivable' && mode === 'delete'
        ? `${formatInr(row.approved_amount)} moved to patient payable.`
        : undefined,
    });
    setAdminTarget(null);
    if (kind === 'receivable' && mode === 'delete') setSelected(null);
    if (selected && kind === 'receipt') {
      try {
        const res = await axios.get('/api/hospital/billing/insurance-receivables', { params: { status: 'all' } });
        setSelected((res.data?.rows || []).find((r) => r.id === selected.id) || null);
      } catch (_) { setSelected(null); }
    }
    load();
  };

  const openRow = (row) => {
    setSelected(row);
    setForm({
      ...emptyForm(),
      amount: row.outstanding > 0 ? Number(row.outstanding).toFixed(2) : '',
    });
    setVoidingId(null);
    setVoidReason('');
  };

  const recordPayment = async () => {
    if (!selected) return;
    setSaving(true);
    try {
      const res = await axios.post(
        `/api/hospital/billing/insurance-receivables/${selected.id}/receipts`,
        {
          amount: parseFloat(form.amount),
          payment_method: form.payment_method,
          payment_date: form.payment_date || null,
          reference: form.reference || null,
          notes: form.notes || null,
        },
      );
      toast({ title: 'Payment recorded', description: `${formatInr(form.amount)} from ${selected.payer_name}` });
      setSelected(res.data && res.data.id ? res.data : null);
      if (res.data?.outstanding > 0) {
        setForm({ ...emptyForm(), amount: Number(res.data.outstanding).toFixed(2) });
      }
      await load();
    } catch (err) {
      toast({
        variant: 'destructive',
        title: 'Could not record payment',
        description: errorMessage(err, 'Check the amount and try again.'),
      });
    } finally {
      setSaving(false);
    }
  };

  const voidReceipt = async (receiptId) => {
    if (!selected) return;
    setSaving(true);
    try {
      const res = await axios.post(
        `/api/hospital/billing/insurance-receivables/${selected.id}/receipts/${receiptId}/void`,
        { reason: voidReason },
      );
      toast({ title: 'Receipt voided' });
      setSelected(res.data && res.data.id ? res.data : null);
      setVoidingId(null);
      setVoidReason('');
      if (res.data?.outstanding > 0) {
        setForm((prev) => ({ ...prev, amount: Number(res.data.outstanding).toFixed(2) }));
      }
      await load();
    } catch (err) {
      toast({
        variant: 'destructive',
        title: 'Could not void receipt',
        description: errorMessage(err, 'Try again.'),
      });
    } finally {
      setSaving(false);
    }
  };

  const totals = data?.totals || {};
  const rows = data?.rows || [];
  const canRecord = selected && Number(selected.outstanding) > 0.01;

  return (
    <div className="space-y-4">
      <div className="flex items-start justify-between gap-3 flex-wrap">
        <div>
          <h1 className="text-2xl font-bold text-gray-900">Insurance receivables</h1>
          <p className="text-sm text-gray-600 max-w-3xl">
            A TPA or insurance approval closes the patient’s bill. The approved amount stays here
            until the insurer pays. Marking it received records the money on that day under Insurance
            in daily collection. It is not added to the patient’s cash.
          </p>
        </div>
        <Button size="sm" variant="outline" onClick={load} disabled={loading} aria-label="Refresh">
          <RefreshCw className={`h-4 w-4 ${loading ? 'animate-spin' : ''}`} />
        </Button>
      </div>

      <div className="grid grid-cols-1 sm:grid-cols-3 gap-3 [&_.text-3xl]:text-2xl">
        <ActionKpiCard
          icon={Shield}
          label="Outstanding"
          value={formatInr(totals.outstanding)}
          sub={`${totals.open_count || 0} still open`}
          tone="amber"
        />
        <ActionKpiCard
          icon={Wallet}
          label="Received"
          value={formatInr(totals.received)}
          sub="In this list"
          tone="green"
        />
        <ActionKpiCard
          icon={Landmark}
          label="Approved"
          value={formatInr(totals.approved)}
          sub={`${totals.count || 0} approvals`}
          tone="blue"
        />
      </div>

      <Card>
        <CardContent className="pt-4">
          <form
            className="flex flex-wrap items-end gap-3"
            onSubmit={(e) => { e.preventDefault(); setAppliedQ(q.trim()); }}
          >
            <div>
              <Label className="text-xs">Status</Label>
              <Select value={status} onValueChange={setStatus}>
                <SelectTrigger className="w-[180px]"><SelectValue /></SelectTrigger>
                <SelectContent>
                  {STATUS_FILTERS.map((s) => (
                    <SelectItem key={s.value} value={s.value}>{s.label}</SelectItem>
                  ))}
                </SelectContent>
              </Select>
            </div>
            <div className="flex-1 min-w-[200px]">
              <Label className="text-xs">Search</Label>
              <Input
                value={q}
                onChange={(e) => setQ(e.target.value)}
                placeholder="Patient, bill, admission, payer, approval ref"
              />
            </div>
            <div>
              <Label className="text-xs">Bill from</Label>
              <Input type="date" value={dateFrom} onChange={(e) => setDateFrom(e.target.value)} />
            </div>
            <div>
              <Label className="text-xs">Bill to</Label>
              <Input type="date" value={dateTo} onChange={(e) => setDateTo(e.target.value)} />
            </div>
            <Button type="submit" size="sm">Search</Button>
          </form>
        </CardContent>
      </Card>

      {error && (
        <div className="rounded-md border border-rose-200 bg-rose-50 px-3 py-2 text-sm text-rose-700">
          {error}
        </div>
      )}

      <Card>
        <CardHeader className="pb-2">
          <CardTitle className="text-base">Approvals</CardTitle>
        </CardHeader>
        <CardContent>
          {loading && !rows.length ? (
            <p className="text-sm text-gray-500 py-6 text-center">Loading…</p>
          ) : !rows.length ? (
            <p className="text-sm text-gray-500 py-6 text-center">
              {status === 'open'
                ? 'No insurer payments are waiting. Closed bills with a TPA or insurance approval show up here.'
                : 'Nothing matches this filter.'}
            </p>
          ) : (
            <div className="overflow-x-auto">
              <table className="w-full text-sm">
                <thead>
                  <tr className="border-b text-left text-gray-500">
                    <th className="pb-2 pr-3 font-medium">Bill</th>
                    <th className="pb-2 pr-3 font-medium">Patient</th>
                    <th className="pb-2 pr-3 font-medium">Payer</th>
                    <th className="pb-2 pr-3 font-medium">Reference</th>
                    <th className="pb-2 pr-3 text-right font-medium">Approved</th>
                    <th className="pb-2 pr-3 text-right font-medium">Received</th>
                    <th className="pb-2 pr-3 text-right font-medium">Outstanding</th>
                    <th className="pb-2 pr-3 font-medium">Status</th>
                    <th className="pb-2 font-medium" />
                  </tr>
                </thead>
                <tbody>
                  {rows.map((row) => {
                    const approvals = row.approvals?.length
                      ? row.approvals
                      : [{ reference: row.approval_reference, amount: row.approved_amount }];
                    return (
                      <Fragment key={row.id}>
                        <tr className="align-top">
                          <td className="pt-2 pr-3">
                            <div className="font-mono text-xs">{row.bill_number}</div>
                            <div className="text-xs text-gray-500">{row.bill_date || ''}</div>
                          </td>
                          <td className="pt-2 pr-3">
                            <div>{row.patient_name || '—'}</div>
                            <div className="text-xs text-gray-500">
                              {row.admission_number || ''}
                              {row.patient_mrn ? ` · ${row.patient_mrn}` : ''}
                            </div>
                          </td>
                          <td className="pt-2 pr-3">{row.payer_name}</td>
                          <td className="pt-2 pr-3 text-xs font-medium">{row.approval_reference || '—'}</td>
                          <td className="pt-2 pr-3 text-right tabular-nums">{formatInr(row.approved_amount)}</td>
                          <td className="pt-2 pr-3 text-right tabular-nums">{formatInr(row.received_amount)}</td>
                          <td className="pt-2 pr-3 text-right tabular-nums text-amber-800">
                            {formatInr(row.outstanding)}
                            {row.pending_age_days != null && (
                              <div className="text-xs text-gray-500 font-normal">{row.pending_age_days}d</div>
                            )}
                          </td>
                          <td className="pt-2 pr-3">{statusBadge(row.status)}</td>
                          <td className="pt-2 text-right">
                            <Button size="sm" variant="outline" onClick={() => openRow(row)}>
                              {row.outstanding > 0.01 ? 'Record payment' : 'Receipts'}
                            </Button>
                            <AdminRowActions
                              onEdit={() => openAdmin('edit', 'receivable', row)}
                              onDelete={() => openAdmin('delete', 'receivable', row)}
                            />
                          </td>
                        </tr>
                        {approvals.map((approval, index) => (
                          <tr key={`${row.id}-ref-${index}`} className="border-b last:border-0 bg-slate-50">
                            <td colSpan={9} className="pb-2 pt-1 pl-3 text-xs">
                              <span className="text-gray-500">Approval reference</span>{' '}
                              <span className="font-medium text-gray-900">{approval.reference || '—'}</span>
                              {approvals.length > 1 && (
                                <span className="text-gray-500"> · {formatInr(approval.amount)}</span>
                              )}
                            </td>
                          </tr>
                        ))}
                      </Fragment>
                    );
                  })}
                </tbody>
              </table>
            </div>
          )}
        </CardContent>
      </Card>

      <Dialog open={!!selected} onOpenChange={(open) => { if (!open) setSelected(null); }}>
        <DialogContent className="max-w-lg">
          <DialogHeader>
            <DialogTitle>Insurer payment</DialogTitle>
          </DialogHeader>
          {selected && (
            <div className="space-y-4">
              <div className="text-sm space-y-1">
                <div className="flex justify-between gap-3">
                  <span className="text-gray-500">Patient</span>
                  <span>{selected.patient_name || '—'} · {selected.admission_number || '—'}</span>
                </div>
                <div className="flex justify-between gap-3">
                  <span className="text-gray-500">Payer</span>
                  <span>{selected.payer_name}</span>
                </div>
                {(selected.approvals?.length ? selected.approvals : [{ reference: selected.approval_reference, amount: selected.approved_amount }]).map((approval, index) => (
                  <div key={`dlg-ref-${index}`} className="flex justify-between gap-3">
                    <span className="text-gray-500">Approval reference</span>
                    <span>
                      {approval.reference || '—'}
                      {selected.approvals?.length > 1 ? ` · ${formatInr(approval.amount)}` : ''}
                    </span>
                  </div>
                ))}
                <div className="flex justify-between gap-3 font-medium">
                  <span>Still outstanding</span>
                  <span>{formatInr(selected.outstanding)}</span>
                </div>
              </div>

              {canRecord && (
                <div className="grid grid-cols-2 gap-3">
                  <div>
                    <Label className="text-xs">Amount received (₹)</Label>
                    <Input
                      type="number"
                      min="0"
                      step="0.01"
                      value={form.amount}
                      onChange={(e) => setForm((p) => ({ ...p, amount: e.target.value }))}
                    />
                  </div>
                  <div>
                    <Label className="text-xs">How it was paid</Label>
                    <Select
                      value={form.payment_method}
                      onValueChange={(v) => setForm((p) => ({ ...p, payment_method: v }))}
                    >
                      <SelectTrigger><SelectValue /></SelectTrigger>
                      <SelectContent>
                        {METHODS.map((m) => (
                          <SelectItem key={m.value} value={m.value}>{m.label}</SelectItem>
                        ))}
                      </SelectContent>
                    </Select>
                  </div>
                  <div>
                    <Label className="text-xs">Date received</Label>
                    <Input
                      type="date"
                      value={form.payment_date}
                      onChange={(e) => setForm((p) => ({ ...p, payment_date: e.target.value }))}
                    />
                  </div>
                  <div>
                    <Label className="text-xs">UTR / cheque / reference</Label>
                    <Input
                      value={form.reference}
                      onChange={(e) => setForm((p) => ({ ...p, reference: e.target.value }))}
                    />
                  </div>
                  <div className="col-span-2">
                    <Label className="text-xs">Notes</Label>
                    <Textarea
                      rows={2}
                      value={form.notes}
                      onChange={(e) => setForm((p) => ({ ...p, notes: e.target.value }))}
                    />
                  </div>
                </div>
              )}

              {(selected.receipts || []).length > 0 && (
                <div className="border rounded divide-y text-sm">
                  {selected.receipts.map((receipt) => (
                    <div key={receipt.id} className={`px-3 py-2 ${receipt.voided_at ? 'opacity-60' : ''}`}>
                      <div className="flex justify-between gap-2">
                        <span>
                          {formatInr(receipt.amount)} · {methodLabel(receipt.payment_method)}
                          {receipt.reference ? ` · ${receipt.reference}` : ''}
                        </span>
                        <span className="text-xs text-gray-500">
                          {receipt.payment_date}
                          <AdminRowActions
                            onEdit={() => openAdmin('edit', 'receipt', receipt)}
                            onDelete={() => openAdmin('delete', 'receipt', receipt)}
                          />
                        </span>
                      </div>
                      <div className="text-xs text-gray-500">
                        {receipt.voided_at
                          ? `Voided${receipt.void_reason ? `: ${receipt.void_reason}` : ''}`
                          : (receipt.received_by_name || '')}
                      </div>
                      {!receipt.voided_at && (
                        voidingId === receipt.id ? (
                          <div className="mt-2 flex gap-2">
                            <Input
                              value={voidReason}
                              onChange={(e) => setVoidReason(e.target.value)}
                              placeholder="Reason for voiding"
                            />
                            <Button size="sm" variant="outline" disabled={saving || !voidReason.trim()}
                                    onClick={() => voidReceipt(receipt.id)}>
                              Void
                            </Button>
                          </div>
                        ) : (
                          <button
                            type="button"
                            className="text-xs text-rose-700 mt-1"
                            onClick={() => { setVoidingId(receipt.id); setVoidReason(''); }}
                          >
                            Void this receipt
                          </button>
                        )
                      )}
                    </div>
                  ))}
                </div>
              )}
            </div>
          )}
          <DialogFooter>
            <Button variant="outline" onClick={() => setSelected(null)}>Close</Button>
            {canRecord && (
              <Button onClick={recordPayment} disabled={saving || !(parseFloat(form.amount) > 0)}>
                {saving ? 'Saving…' : 'Mark received'}
              </Button>
            )}
          </DialogFooter>
        </DialogContent>
      </Dialog>

      <AdminReasonDialog
        open={!!adminTarget}
        mode={adminTarget?.mode}
        title={adminTarget
          ? `${adminTarget.mode === 'delete' ? 'Delete' : 'Edit'} ${adminTarget.kind === 'receipt' ? 'insurer receipt' : 'insurance receivable'}`
          : ''}
        description={adminTarget?.mode === 'delete'
          ? (adminTarget?.kind === 'receipt'
            ? 'Permanently deletes this receipt (not just void). Outstanding and day-wise collections are recalculated.'
            : `Permanently deletes the receivable and all its receipts, and removes the insurer claim: the ${formatInr(adminTarget?.row?.approved_amount)} payer share moves to patient payable on bill ${adminTarget?.row?.bill_number || ''}. The admission's scheme approvals are voided, the bill status is recalculated and the receivable will not come back. Insurer receipts drop out of day-wise collections.`)
          : (adminTarget?.kind === 'receivable'
            ? 'Changing the approved amount also changes the payer share on the final bill, so the patient portion and bill status are recalculated. Outstanding and day-wise collections follow.'
            : 'Outstanding, status and day-wise collections are recalculated.')}
        onCancel={() => setAdminTarget(null)}
        onConfirm={confirmAdmin}
      >
        {adminTarget?.mode === 'edit' && adminTarget.kind === 'receipt' && (
          <div className="grid grid-cols-2 gap-3">
            <div>
              <Label>Amount</Label>
              <Input type="number" min="0" step="0.01" value={adminForm.amount}
                onChange={(e) => setAdminForm({ ...adminForm, amount: e.target.value })} />
            </div>
            <div>
              <Label>Method</Label>
              <select className="h-9 w-full rounded-md border border-input bg-white px-2 text-sm"
                value={adminForm.payment_method}
                onChange={(e) => setAdminForm({ ...adminForm, payment_method: e.target.value })}>
                {METHODS.map((m) => <option key={m.value} value={m.value}>{m.label}</option>)}
              </select>
            </div>
            <div>
              <Label>Date received</Label>
              <Input type="date" value={adminForm.payment_date}
                onChange={(e) => setAdminForm({ ...adminForm, payment_date: e.target.value })} />
            </div>
            <div>
              <Label>Reference</Label>
              <Input value={adminForm.reference}
                onChange={(e) => setAdminForm({ ...adminForm, reference: e.target.value })} />
            </div>
            {adminTarget.row.voided_at && (
              <label className="col-span-2 flex items-center gap-2 text-sm">
                <input type="checkbox" checked={!!adminForm.restore}
                  onChange={(e) => setAdminForm({ ...adminForm, restore: e.target.checked })} />
                Restore this voided receipt
              </label>
            )}
          </div>
        )}
        {adminTarget?.mode === 'edit' && adminTarget.kind === 'receivable' && (
          <div className="grid grid-cols-2 gap-3">
            <div className="col-span-2">
              <Label>Payer</Label>
              <Input value={adminForm.payer_name}
                onChange={(e) => setAdminForm({ ...adminForm, payer_name: e.target.value })} />
            </div>
            <div>
              <Label>Approval reference</Label>
              <Input value={adminForm.approval_reference}
                onChange={(e) => setAdminForm({ ...adminForm, approval_reference: e.target.value })} />
            </div>
            <div>
              <Label>Approved amount</Label>
              <Input type="number" min="0" step="0.01" value={adminForm.approved_amount}
                onChange={(e) => setAdminForm({ ...adminForm, approved_amount: e.target.value })} />
            </div>
          </div>
        )}
      </AdminReasonDialog>
    </div>
  );
}
