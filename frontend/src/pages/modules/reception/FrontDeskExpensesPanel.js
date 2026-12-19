import React, { useCallback, useEffect, useState } from 'react';
import axios from 'axios';
import { Card, CardContent, CardHeader, CardTitle } from '../../../components/ui/card';
import { Button } from '../../../components/ui/button';
import { Input } from '../../../components/ui/input';
import { Label } from '../../../components/ui/label';
import { Textarea } from '../../../components/ui/textarea';
import { Select, SelectContent, SelectItem, SelectTrigger, SelectValue } from '../../../components/ui/select';
import { Loader2 } from 'lucide-react';
import { formatInr } from '../billing/BillingReportControls';
import { localDateString } from '../../../utils/localDate';
import {
  AdminReasonDialog, AdminRowActions, adminOverrideDelete, adminOverrideUpdate, useIsOverrideAdmin,
} from '../../../components/admin/AdminOverride';

const AO = '/api/admin-override/billing';

function errorMessage(err, fallback) {
  const detail = err?.response?.data?.detail;
  if (typeof detail === 'string') return detail;
  if (Array.isArray(detail) && detail[0]?.msg) return String(detail[0].msg);
  return fallback;
}

export default function FrontDeskExpensesPanel({ dateFrom, dateTo, onChanged }) {
  const [loading, setLoading] = useState(false);
  const [saving, setSaving] = useState(false);
  const [error, setError] = useState('');
  const [expenses, setExpenses] = useState([]);
  const [total, setTotal] = useState(0);
  const [categories, setCategories] = useState([]);
  const [methods, setMethods] = useState([]);
  const [expenseDate, setExpenseDate] = useState(dateTo || localDateString());
  const [amount, setAmount] = useState('');
  const [categoryId, setCategoryId] = useState('');
  const [newCategory, setNewCategory] = useState('');
  const [paymentMethod, setPaymentMethod] = useState('cash');
  const [description, setDescription] = useState('');
  const [voidingId, setVoidingId] = useState(null);
  const [voidReason, setVoidReason] = useState('');
  // Super Admin / Hospital Admin edit + hard delete: { mode, kind: 'expense'|'category', row }
  const isOverrideAdmin = useIsOverrideAdmin();
  const [adminTarget, setAdminTarget] = useState(null);
  const [adminForm, setAdminForm] = useState({});

  useEffect(() => {
    setExpenseDate(dateTo || localDateString());
  }, [dateTo]);

  const openAdmin = (mode, kind, row) => {
    setAdminForm(kind === 'expense'
      ? {
        expense_date: row.expense_date, amount: String(row.amount), category_id: row.category_id ? String(row.category_id) : '',
        description: row.description || '', payment_method: row.payment_method,
      }
      : { name: row.name });
    setAdminTarget({ mode, kind, row });
  };

  const confirmAdmin = async (reason) => {
    const { mode, kind, row } = adminTarget;
    const url = `${AO}/${kind === 'expense' ? 'expenses' : 'expense-categories'}/${row.id}`;
    if (mode === 'delete') {
      await adminOverrideDelete(url, reason);
    } else {
      const payload = {};
      if (kind === 'expense') {
        if (adminForm.expense_date !== row.expense_date) payload.expense_date = adminForm.expense_date;
        if (Number(adminForm.amount) !== Number(row.amount)) payload.amount = Number(adminForm.amount);
        if (adminForm.category_id && Number(adminForm.category_id) !== Number(row.category_id)) {
          payload.category_id = Number(adminForm.category_id);
        }
        if (adminForm.description.trim() !== (row.description || '')) payload.description = adminForm.description.trim();
        if (adminForm.payment_method !== row.payment_method) payload.payment_method = adminForm.payment_method;
      } else if (adminForm.name.trim() !== row.name) {
        payload.name = adminForm.name.trim();
      }
      if (!Object.keys(payload).length) throw new Error('Nothing changed');
      await adminOverrideUpdate(url, reason, payload);
    }
    setAdminTarget(null);
    await load();
    onChanged?.();
  };

  const load = useCallback(async () => {
    setLoading(true);
    setError('');
    try {
      const res = await axios.get('/api/hospital/front-desk-expenses', {
        params: { date_from: dateFrom, date_to: dateTo },
      });
      setExpenses(res.data?.expenses || []);
      setTotal(Number(res.data?.total || 0));
      setCategories(res.data?.categories || []);
      setMethods(res.data?.payment_methods || []);
    } catch (err) {
      setExpenses([]);
      setTotal(0);
      setError(errorMessage(err, 'Could not load expenses.'));
    } finally {
      setLoading(false);
    }
  }, [dateFrom, dateTo]);

  useEffect(() => { load(); }, [load]);

  const save = async (event) => {
    event.preventDefault();
    setSaving(true);
    setError('');
    try {
      const payload = {
        expense_date: expenseDate,
        amount: Number(amount),
        description,
        payment_method: paymentMethod,
      };
      if (newCategory.trim()) payload.category = newCategory.trim();
      else payload.category_id = Number(categoryId);
      await axios.post('/api/hospital/front-desk-expenses', payload);
      setAmount('');
      setDescription('');
      setNewCategory('');
      setVoidingId(null);
      await load();
      if (onChanged) onChanged();
    } catch (err) {
      setError(errorMessage(err, 'Could not save this expense.'));
    } finally {
      setSaving(false);
    }
  };

  const addCategory = async () => {
    const name = newCategory.trim();
    if (!name) return;
    setSaving(true);
    setError('');
    try {
      const res = await axios.post('/api/hospital/front-desk-expense-categories', { name });
      const saved = res.data;
      setCategories((current) => {
        if (current.some((item) => item.id === saved.id)) return current;
        return [...current, saved].sort((a, b) => a.name.localeCompare(b.name));
      });
      setCategoryId(String(saved.id));
      setNewCategory('');
    } catch (err) {
      setError(errorMessage(err, 'Could not save this category.'));
    } finally {
      setSaving(false);
    }
  };

  const remove = async (id) => {
    setSaving(true);
    setError('');
    try {
      await axios.post(`/api/hospital/front-desk-expenses/${id}/void`, { reason: voidReason });
      setVoidingId(null);
      setVoidReason('');
      await load();
      if (onChanged) onChanged();
    } catch (err) {
      setError(errorMessage(err, 'Could not remove this expense.'));
    } finally {
      setSaving(false);
    }
  };

  return (
    <Card>
      <CardHeader>
        <CardTitle className="text-base">Front-desk expenses</CardTitle>
        <p className="text-xs font-normal text-gray-500 mt-1">
          Money paid out from the desk. The total is deducted from that day’s net on the daily breakdown.
        </p>
      </CardHeader>
      <CardContent className="space-y-4">
        {error && (
          <div className="rounded-md border border-rose-200 bg-rose-50 px-3 py-2 text-sm text-rose-700">
            {error}
          </div>
        )}
        <form onSubmit={save} className="grid gap-3 md:grid-cols-2">
          <div>
            <Label className="text-xs">Date</Label>
            <Input type="date" value={expenseDate} max={localDateString()} onChange={(e) => setExpenseDate(e.target.value)} required />
          </div>
          <div>
            <Label className="text-xs">Amount</Label>
            <Input
              type="number"
              min="0.01"
              step="0.01"
              value={amount}
              onChange={(e) => setAmount(e.target.value)}
              placeholder="0.00"
              required
            />
          </div>
          <div>
            <Label className="text-xs">Category</Label>
            {categories.length > 0 ? (
              <Select
                value={categoryId || undefined}
                onValueChange={(value) => { setCategoryId(value); setNewCategory(''); }}
              >
                <SelectTrigger><SelectValue placeholder="Select a category" /></SelectTrigger>
                <SelectContent>
                  {categories.map((item) => (
                    <SelectItem key={item.id} value={String(item.id)}>{item.name}</SelectItem>
                  ))}
                </SelectContent>
              </Select>
            ) : (
              <p className="text-xs text-gray-500 mb-1">No categories yet. Type one below.</p>
            )}
            <div className="mt-2 flex gap-2">
              <Input
                value={newCategory}
                onChange={(e) => {
                  setNewCategory(e.target.value);
                  if (e.target.value.trim()) setCategoryId('');
                }}
                placeholder={categories.length ? 'Or type a new category' : 'Category name'}
                maxLength={80}
              />
              <Button type="button" variant="outline" disabled={saving || !newCategory.trim()} onClick={addCategory}>
                Add
              </Button>
            </div>
          </div>
          <div>
            <Label className="text-xs">Paid from</Label>
            <Select value={paymentMethod} onValueChange={setPaymentMethod}>
              <SelectTrigger><SelectValue /></SelectTrigger>
              <SelectContent>
                {methods.map((item) => (
                  <SelectItem key={item.id} value={item.id}>{item.label}</SelectItem>
                ))}
              </SelectContent>
            </Select>
          </div>
          <div className="md:col-span-2">
            <Label className="text-xs">What was it for</Label>
            <Textarea
              value={description}
              onChange={(e) => setDescription(e.target.value)}
              maxLength={300}
              rows={2}
              placeholder="Tea for the waiting area, courier to the lab, ..."
              required
            />
          </div>
          <div>
            <Button type="submit" disabled={saving || (!categoryId && !newCategory.trim())}>
              {saving ? <Loader2 className="h-4 w-4 mr-1 animate-spin" /> : null}
              Add expense
            </Button>
          </div>
        </form>

        {loading ? (
          <Loader2 className="h-5 w-5 animate-spin text-gray-400" />
        ) : expenses.length === 0 ? (
          <p className="text-sm text-gray-500">No expenses in this date range.</p>
        ) : (
          <div className="overflow-x-auto">
            <table className="w-full text-sm">
              <thead>
                <tr className="border-b text-left text-gray-500">
                  <th className="pb-2 pr-3">Date</th>
                  <th className="pb-2 pr-3">Category</th>
                  <th className="pb-2 pr-3">Details</th>
                  <th className="pb-2 pr-3">Paid from</th>
                  <th className="pb-2 pr-3 text-right">Amount</th>
                  <th className="pb-2" />
                </tr>
              </thead>
              <tbody>
                {expenses.map((row) => (
                  <tr key={row.id} className="border-b align-top">
                    <td className="py-2 pr-3 whitespace-nowrap">{row.expense_date}</td>
                    <td className="py-2 pr-3 whitespace-nowrap">{row.category_label}</td>
                    <td className="py-2 pr-3">
                      <div>{row.description}</div>
                      <div className="text-[11px] text-gray-400">{row.created_by_name}</div>
                      {voidingId === row.id && (
                        <div className="mt-2 flex flex-wrap gap-2">
                          <Input
                            value={voidReason}
                            onChange={(e) => setVoidReason(e.target.value)}
                            placeholder="Reason for removing"
                            className="h-8 max-w-xs"
                          />
                          <Button type="button" size="sm" variant="destructive" disabled={saving} onClick={() => remove(row.id)}>
                            Remove
                          </Button>
                          <Button type="button" size="sm" variant="outline" onClick={() => { setVoidingId(null); setVoidReason(''); }}>
                            Cancel
                          </Button>
                        </div>
                      )}
                    </td>
                    <td className="py-2 pr-3 whitespace-nowrap">{row.payment_method_label}</td>
                    <td className="py-2 pr-3 text-right whitespace-nowrap">{formatInr(row.amount)}</td>
                    <td className="py-2 text-right whitespace-nowrap">
                      {voidingId !== row.id && (
                        <Button type="button" size="sm" variant="ghost" onClick={() => { setVoidingId(row.id); setVoidReason(''); }}>
                          Remove
                        </Button>
                      )}
                      <AdminRowActions
                        onEdit={() => openAdmin('edit', 'expense', row)}
                        onDelete={() => openAdmin('delete', 'expense', row)}
                      />
                    </td>
                  </tr>
                ))}
              </tbody>
              <tfoot>
                <tr className="font-semibold">
                  <td className="py-2 pr-3" colSpan={4}>Total deducted</td>
                  <td className="py-2 pr-3 text-right">{formatInr(total)}</td>
                  <td />
                </tr>
              </tfoot>
            </table>
          </div>
        )}

        {isOverrideAdmin && categories.length > 0 && (
          <div className="border-t pt-3">
            <p className="text-xs font-medium text-gray-500 mb-2">Expense categories (admin)</p>
            <div className="flex flex-wrap gap-2">
              {categories.map((cat) => (
                <span key={cat.id} className="inline-flex items-center rounded border bg-gray-50 pl-2 text-xs">
                  {cat.name}
                  <AdminRowActions
                    onEdit={() => openAdmin('edit', 'category', cat)}
                    onDelete={() => openAdmin('delete', 'category', cat)}
                  />
                </span>
              ))}
            </div>
          </div>
        )}
      </CardContent>

      <AdminReasonDialog
        open={!!adminTarget}
        mode={adminTarget?.mode}
        title={adminTarget
          ? `${adminTarget.mode === 'delete' ? 'Delete' : 'Edit'} ${adminTarget.kind === 'expense' ? 'expense' : `category "${adminTarget.row.name}"`}`
          : ''}
        description={adminTarget?.kind === 'category'
          ? (adminTarget?.mode === 'delete'
            ? 'Deletes the category. Expenses filed under it keep their amount and category text.'
            : 'Renames the category on every expense filed under it.')
          : (adminTarget?.mode === 'delete'
            ? 'Permanently deletes the expense. The daily collection net is recalculated.'
            : 'The daily collection net is recalculated for the old and new dates.')}
        onCancel={() => setAdminTarget(null)}
        onConfirm={confirmAdmin}
      >
        {adminTarget?.mode === 'edit' && adminTarget.kind === 'expense' && (
          <div className="grid grid-cols-2 gap-3">
            <div>
              <Label className="text-xs">Date</Label>
              <Input type="date" value={adminForm.expense_date}
                onChange={(e) => setAdminForm({ ...adminForm, expense_date: e.target.value })} />
            </div>
            <div>
              <Label className="text-xs">Amount</Label>
              <Input type="number" min="0.01" step="0.01" value={adminForm.amount}
                onChange={(e) => setAdminForm({ ...adminForm, amount: e.target.value })} />
            </div>
            <div>
              <Label className="text-xs">Category</Label>
              <select className="h-9 w-full rounded-md border border-input bg-white px-2 text-sm"
                value={adminForm.category_id}
                onChange={(e) => setAdminForm({ ...adminForm, category_id: e.target.value })}>
                {!adminForm.category_id && <option value="">{adminTarget.row.category_label}</option>}
                {categories.map((c) => <option key={c.id} value={String(c.id)}>{c.name}</option>)}
              </select>
            </div>
            <div>
              <Label className="text-xs">Paid from</Label>
              <select className="h-9 w-full rounded-md border border-input bg-white px-2 text-sm"
                value={adminForm.payment_method}
                onChange={(e) => setAdminForm({ ...adminForm, payment_method: e.target.value })}>
                {methods.map((m) => <option key={m.id} value={m.id}>{m.label}</option>)}
              </select>
            </div>
            <div className="col-span-2">
              <Label className="text-xs">What was it for</Label>
              <Textarea rows={2} maxLength={300} value={adminForm.description}
                onChange={(e) => setAdminForm({ ...adminForm, description: e.target.value })} />
            </div>
          </div>
        )}
        {adminTarget?.mode === 'edit' && adminTarget.kind === 'category' && (
          <div>
            <Label className="text-xs">Name</Label>
            <Input maxLength={80} value={adminForm.name}
              onChange={(e) => setAdminForm({ ...adminForm, name: e.target.value })} />
          </div>
        )}
      </AdminReasonDialog>
    </Card>
  );
}
