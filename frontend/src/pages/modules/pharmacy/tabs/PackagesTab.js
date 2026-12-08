import React, { useCallback, useEffect, useMemo, useState } from 'react';
import axios from 'axios';
import { Card, CardContent } from '../../../../components/ui/card';
import { Button } from '../../../../components/ui/button';
import { Input } from '../../../../components/ui/input';
import { Label } from '../../../../components/ui/label';
import { Textarea } from '../../../../components/ui/textarea';
import { Badge } from '../../../../components/ui/badge';
import { Dialog, DialogContent, DialogFooter, DialogHeader, DialogTitle } from '../../../../components/ui/dialog';
import { useToast } from '../../../../hooks/use-toast';
import { Plus, Pencil, Trash2, Search, RefreshCw } from 'lucide-react';
import PharmacyMedicinePicker from '../../../../components/pharmacy/PharmacyMedicinePicker';
import { errMsg } from '../../PharmacyModule';
import { displayPharmacyNumericInput, lineGrossBeforeDiscount, pharmacyNoSpinInputClass } from '../../../../utils/pharmacyUnits';

const emptyForm = () => ({
  package_code: '',
  name: '',
  description: '',
  package_price: '',
  is_active: true,
  items: [],
});

function lineAmount(row) {
  const qty = parseFloat(row?.quantity) || 0;
  if (qty <= 0) return 0;
  return lineGrossBeforeDiscount({
    medicine: row,
    qty_tabs: qty,
    qty_strips: 0,
    rate_tier: 'A',
  });
}

function money(n) {
  return `₹${(Number(n) || 0).toFixed(2)}`;
}

export default function PackagesTab() {
  const { toast } = useToast();
  const [packages, setPackages] = useState([]);
  const [search, setSearch] = useState('');
  const [loading, setLoading] = useState(false);
  const [open, setOpen] = useState(false);
  const [editing, setEditing] = useState(null);
  const [form, setForm] = useState(emptyForm);
  const [saving, setSaving] = useState(false);
  const [draftMedicine, setDraftMedicine] = useState(null);
  const [draftQty, setDraftQty] = useState('1');

  const load = useCallback(async () => {
    setLoading(true);
    try {
      const params = { active_only: false };
      if (search.trim()) params.search = search.trim();
      const r = await axios.get('/api/pharmacy/packages', { params });
      setPackages(r.data || []);
    } catch (e) {
      toast({ variant: 'destructive', title: 'Failed to load packages', description: errMsg(e) });
    } finally {
      setLoading(false);
    }
  }, [search, toast]);

  useEffect(() => { load(); }, [load]);

  const catalogTotal = useMemo(
    () => form.items.reduce((sum, row) => sum + lineAmount(row), 0),
    [form.items],
  );
  const packagePrice = parseFloat(form.package_price);
  const discountPct = catalogTotal > 0 && packagePrice >= 0 && packagePrice < catalogTotal
    ? ((1 - packagePrice / catalogTotal) * 100)
    : 0;

  const openNew = () => {
    setEditing(null);
    setForm(emptyForm());
    setDraftMedicine(null);
    setDraftQty('1');
    setOpen(true);
  };

  const openEdit = (pkg) => {
    setEditing(pkg);
    setForm({
      package_code: pkg.package_code || '',
      name: pkg.name || '',
      description: pkg.description || '',
      package_price: pkg.package_price ?? '',
      is_active: pkg.is_active !== false,
      items: (pkg.items || []).map((it) => ({
        medicine_id: it.medicine_id,
        quantity: it.quantity,
        name: it.medicine_name,
        medicine_code: it.medicine_code,
        rate_a: it.rate_a,
        rate_b: it.rate_b,
        mrp: it.mrp,
        unit_price: it.unit_price,
        strip_conversion_factor: it.strip_conversion_factor,
        decimal_supported: it.decimal_supported,
      })),
    });
    setDraftMedicine(null);
    setDraftQty('1');
    setOpen(true);
  };

  const addDraftItem = () => {
    if (!draftMedicine?.id) {
      toast({ variant: 'destructive', title: 'Choose a medicine' });
      return;
    }
    const qty = parseFloat(draftQty);
    if (!qty || qty <= 0) {
      toast({ variant: 'destructive', title: 'Enter a quantity' });
      return;
    }
    if (form.items.some((it) => it.medicine_id === draftMedicine.id)) {
      toast({ variant: 'destructive', title: 'That medicine is already in this package' });
      return;
    }
    setForm((s) => ({
      ...s,
      items: [...s.items, {
        medicine_id: draftMedicine.id,
        quantity: qty,
        name: draftMedicine.name,
        medicine_code: draftMedicine.medicine_code,
        rate_a: draftMedicine.rate_a,
        rate_b: draftMedicine.rate_b,
        mrp: draftMedicine.mrp,
        unit_price: draftMedicine.unit_price,
        strip_conversion_factor: draftMedicine.strip_conversion_factor,
        decimal_supported: draftMedicine.decimal_supported,
      }],
    }));
    setDraftMedicine(null);
    setDraftQty('1');
  };

  const save = async () => {
    if (!form.package_code.trim() || !form.name.trim()) {
      toast({ variant: 'destructive', title: 'Code and name are required' });
      return;
    }
    if (form.package_price === '' || Number.isNaN(packagePrice) || packagePrice < 0) {
      toast({ variant: 'destructive', title: 'Enter the package price' });
      return;
    }
    if (!form.items.length) {
      toast({ variant: 'destructive', title: 'Add at least one medicine' });
      return;
    }
    const payload = {
      package_code: form.package_code.trim(),
      name: form.name.trim(),
      description: form.description.trim() || null,
      package_price: packagePrice,
      items: form.items.map((it) => ({
        medicine_id: it.medicine_id,
        quantity: parseFloat(it.quantity),
      })),
    };
    if (editing) payload.is_active = !!form.is_active;
    setSaving(true);
    try {
      if (editing) {
        await axios.put(`/api/pharmacy/packages/${editing.id}`, payload);
        toast({ title: 'Package updated' });
      } else {
        await axios.post('/api/pharmacy/packages', payload);
        toast({ title: 'Package created' });
      }
      setOpen(false);
      load();
    } catch (e) {
      toast({ variant: 'destructive', title: 'Save failed', description: errMsg(e) });
    } finally {
      setSaving(false);
    }
  };

  const deactivate = async (pkg) => {
    if (!window.confirm(`Deactivate package "${pkg.name}"? It will no longer appear on the sales counter.`)) return;
    try {
      await axios.delete(`/api/pharmacy/packages/${pkg.id}`);
      toast({ title: 'Package deactivated' });
      load();
    } catch (e) {
      toast({ variant: 'destructive', title: 'Could not deactivate', description: errMsg(e) });
    }
  };

  return (
    <div className="space-y-4">
      <div className="flex flex-col md:flex-row md:items-center justify-between gap-3">
        <div className="relative flex-1 max-w-sm">
          <Search className="absolute left-3 top-1/2 -translate-y-1/2 h-4 w-4 text-gray-400" />
          <Input
            placeholder="Search packages…"
            value={search}
            onChange={(e) => setSearch(e.target.value)}
            className="pl-10"
          />
        </div>
        <div className="flex gap-2">
          <Button variant="outline" size="sm" onClick={load} disabled={loading}>
            <RefreshCw className={`h-4 w-4 ${loading ? 'animate-spin' : ''}`} />
          </Button>
          <Button size="sm" onClick={openNew}>
            <Plus className="h-4 w-4 mr-1.5" /> Add Package
          </Button>
        </div>
      </div>

      {packages.length === 0 ? (
        <Card>
          <CardContent className="py-12 text-center text-gray-500">
            {loading ? 'Loading packages…' : 'No packages yet. Bundle medicines here, then sell the kit from the sales counter.'}
          </CardContent>
        </Card>
      ) : (
        <div className="space-y-3">
          {packages.map((pkg) => (
            <Card key={pkg.id} className={!pkg.is_active ? 'opacity-60' : ''}>
              <CardContent className="py-4">
                <div className="flex items-start justify-between gap-3">
                  <div className="min-w-0 flex-1">
                    <div className="flex items-center gap-2 flex-wrap">
                      <span className="font-semibold">{pkg.name}</span>
                      <Badge variant="outline" className="text-xs">{pkg.package_code}</Badge>
                      {!pkg.is_active && <Badge variant="destructive" className="text-xs">Inactive</Badge>}
                      {pkg.discount_percentage > 0 && (
                        <Badge className="bg-green-100 text-green-700 text-xs">{pkg.discount_percentage}% off</Badge>
                      )}
                    </div>
                    <div className="flex items-center gap-3 text-sm text-gray-500 mt-1 flex-wrap">
                      <span className="line-through text-gray-400">{money(pkg.actual_price)}</span>
                      <span className="font-semibold text-gray-800">{money(pkg.package_price)}</span>
                      <span>{(pkg.items || []).length} medicines</span>
                    </div>
                    {pkg.description && <p className="text-xs text-gray-400 mt-1">{pkg.description}</p>}
                    <div className="flex flex-wrap gap-1.5 mt-2">
                      {(pkg.items || []).map((it) => (
                        <Badge key={it.id} variant="secondary" className="text-xs font-normal">
                          {it.medicine_name} × {it.quantity}
                        </Badge>
                      ))}
                    </div>
                  </div>
                  <div className="flex gap-1 shrink-0">
                    <Button variant="ghost" size="sm" onClick={() => openEdit(pkg)}>
                      <Pencil className="h-4 w-4" />
                    </Button>
                    {pkg.is_active && (
                      <Button variant="ghost" size="sm" className="text-red-500" onClick={() => deactivate(pkg)}>
                        <Trash2 className="h-4 w-4" />
                      </Button>
                    )}
                  </div>
                </div>
              </CardContent>
            </Card>
          ))}
        </div>
      )}

      <Dialog open={open} onOpenChange={setOpen}>
        <DialogContent className="max-w-2xl max-h-[90vh] overflow-y-auto">
          <DialogHeader>
            <DialogTitle>{editing ? 'Edit package' : 'New medicine package'}</DialogTitle>
          </DialogHeader>
          <div className="space-y-3">
            <div className="grid grid-cols-1 sm:grid-cols-2 gap-3">
              <div>
                <Label>Code *</Label>
                <Input
                  value={form.package_code}
                  onChange={(e) => setForm((s) => ({ ...s, package_code: e.target.value }))}
                  placeholder="e.g. FEVER-KIT"
                  maxLength={20}
                />
              </div>
              <div>
                <Label>Name *</Label>
                <Input
                  value={form.name}
                  onChange={(e) => setForm((s) => ({ ...s, name: e.target.value }))}
                  placeholder="e.g. Fever kit"
                />
              </div>
            </div>
            <div>
              <Label>Description</Label>
              <Textarea
                value={form.description}
                onChange={(e) => setForm((s) => ({ ...s, description: e.target.value }))}
                rows={2}
              />
            </div>
            <div>
              <Label>Package price *</Label>
              <Input
                className={pharmacyNoSpinInputClass}
                type="number"
                min="0"
                step="0.01"
                value={form.package_price}
                onChange={(e) => setForm((s) => ({ ...s, package_price: e.target.value }))}
              />
              <p className="text-[11px] text-muted-foreground mt-1">
                Catalog total at Rate A {money(catalogTotal)}
                {discountPct > 0 ? ` · ${discountPct.toFixed(2)}% off when this package is added at the counter` : '. The counter adds each medicine as its own line.'}
              </p>
            </div>
            {editing && (
              <label className="flex items-center gap-2 text-sm">
                <input
                  type="checkbox"
                  checked={!!form.is_active}
                  onChange={(e) => setForm((s) => ({ ...s, is_active: e.target.checked }))}
                />
                Active on the sales counter
              </label>
            )}

            <div className="border rounded-md p-3 space-y-2">
              <Label>Medicines</Label>
              <p className="text-[11px] text-muted-foreground">
                Quantity is in tablets (base units). A strip of 10 is quantity 10.
              </p>
              <div className="flex flex-col sm:flex-row gap-2 sm:items-end">
                <div className="flex-1">
                  <PharmacyMedicinePicker
                    inlineMenu
                    value={draftMedicine?.id || null}
                    medicine={draftMedicine}
                    onSelect={(med) => {
                      setDraftMedicine(med);
                      setDraftQty('1');
                    }}
                    placeholder="Search medicine to add…"
                  />
                </div>
                <div className="w-full sm:w-28">
                  <Label className="text-xs">Qty</Label>
                  <Input
                    className={pharmacyNoSpinInputClass}
                    type="number"
                    min="0"
                    step="1"
                    value={draftQty}
                    onChange={(e) => setDraftQty(e.target.value)}
                  />
                </div>
                <Button type="button" variant="outline" onClick={addDraftItem}>
                  <Plus className="h-4 w-4 mr-1" /> Add
                </Button>
              </div>
              {form.items.length === 0 ? (
                <p className="text-sm text-gray-500 py-2">No medicines in this package yet.</p>
              ) : (
                <table className="w-full text-sm">
                  <thead>
                    <tr className="border-b text-left text-gray-500">
                      <th className="py-1.5 pr-2">Medicine</th>
                      <th className="py-1.5 px-2 w-24">Qty</th>
                      <th className="py-1.5 px-2 text-right">Rate A</th>
                      <th className="py-1.5 w-8" />
                    </tr>
                  </thead>
                  <tbody>
                    {form.items.map((it) => (
                      <tr key={it.medicine_id} className="border-b">
                        <td className="py-1.5 pr-2">
                          <div className="font-medium">{it.name}</div>
                          <div className="text-[11px] text-gray-500">{it.medicine_code}</div>
                        </td>
                        <td className="py-1.5 px-2">
                          <Input
                            className={pharmacyNoSpinInputClass}
                            type="number"
                            min="0"
                            step={it.decimal_supported ? '0.5' : '1'}
                            value={displayPharmacyNumericInput(it.quantity)}
                            onChange={(e) => setForm((s) => ({
                              ...s,
                              items: s.items.map((row) => (
                                row.medicine_id === it.medicine_id
                                  ? { ...row, quantity: e.target.value }
                                  : row
                              )),
                            }))}
                          />
                        </td>
                        <td className="py-1.5 px-2 text-right whitespace-nowrap">
                          {money(lineAmount(it))}
                        </td>
                        <td className="py-1.5 text-right">
                          <Button
                            type="button"
                            variant="ghost"
                            size="sm"
                            className="h-7 w-7 p-0 text-red-500"
                            onClick={() => setForm((s) => ({
                              ...s,
                              items: s.items.filter((row) => row.medicine_id !== it.medicine_id),
                            }))}
                          >
                            <Trash2 className="h-3.5 w-3.5" />
                          </Button>
                        </td>
                      </tr>
                    ))}
                  </tbody>
                </table>
              )}
            </div>
          </div>
          <DialogFooter>
            <Button variant="outline" onClick={() => setOpen(false)}>Cancel</Button>
            <Button onClick={save} disabled={saving}>{editing ? 'Save' : 'Create'}</Button>
          </DialogFooter>
        </DialogContent>
      </Dialog>
    </div>
  );
}
