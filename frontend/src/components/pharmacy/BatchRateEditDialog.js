import React, { useEffect, useState } from 'react';
import axios from 'axios';
import { Dialog, DialogContent, DialogFooter, DialogHeader, DialogTitle } from '../ui/dialog';
import { Button } from '../ui/button';
import { Input } from '../ui/input';
import { Label } from '../ui/label';
import { Textarea } from '../ui/textarea';
import { useToast } from '../../hooks/use-toast';
import { formatMoney, pharmacyNoSpinInputClass, roundMoney } from '../../utils/pharmacyUnits';

const FIELDS = [
  { key: 'mrp', label: 'MRP' },
  { key: 'rate_a', label: 'Rate A' },
  { key: 'rate_b', label: 'Rate B' },
];

function apiError(e) {
  const detail = e?.response?.data?.detail;
  if (typeof detail === 'string') return detail;
  if (Array.isArray(detail)) return detail.map((d) => d?.msg).filter(Boolean).join('; ') || 'Update failed';
  return 'Update failed';
}

/**
 * Permanently change a batch's MRP / Rate A / Rate B (per strip/sheet).
 * Future sales use the new rates; existing sales keep theirs.
 * Allowed roles: pharmacy_admin, hospital_admin, super_admin (enforced server-side).
 */
export default function BatchRateEditDialog({ batch, open, onOpenChange, onSaved }) {
  const { toast } = useToast();
  const [values, setValues] = useState({ mrp: '', rate_a: '', rate_b: '' });
  const [reason, setReason] = useState('');
  const [saving, setSaving] = useState(false);

  useEffect(() => {
    if (!open || !batch) return;
    setValues({
      mrp: batch.mrp ? String(batch.mrp) : '',
      rate_a: batch.rate_a ? String(batch.rate_a) : '',
      rate_b: batch.rate_b ? String(batch.rate_b) : '',
    });
    setReason('');
  }, [open, batch]);

  if (!batch) return null;

  const parsed = Object.fromEntries(FIELDS.map(({ key }) => {
    const raw = values[key];
    return [key, raw === '' ? 0 : parseFloat(raw)];
  }));
  const invalid = FIELDS.filter(({ key }) => !Number.isFinite(parsed[key]) || parsed[key] < 0);
  const mrp = parsed.mrp > 0 ? parsed.mrp : 0;
  const aboveMrp = mrp > 0
    ? FIELDS.filter(({ key }) => key !== 'mrp' && parsed[key] > mrp + 0.004).map((f) => f.label)
    : [];
  const changed = FIELDS.some(({ key }) => roundMoney(parsed[key]) !== roundMoney(batch[key] || 0));
  const reasonOk = reason.trim().length >= 3;
  const canSave = !saving && invalid.length === 0 && changed && reasonOk;
  const scf = Math.max(1, parseInt(batch.strip_conversion_factor, 10) || 1);

  const save = async () => {
    if (!canSave) return;
    setSaving(true);
    try {
      const body = { reason: reason.trim() };
      FIELDS.forEach(({ key }) => { body[key] = roundMoney(parsed[key]); });
      const r = await axios.patch(`/api/pharmacy/batches/${batch.id}/rates`, body);
      const warnings = r.data?.warnings || [];
      toast({
        title: `Rates updated for batch ${batch.batch_number}`,
        description: warnings.length ? warnings.join('; ') : 'New sales will use these rates.',
      });
      onSaved?.(r.data);
      onOpenChange(false);
    } catch (e) {
      toast({ variant: 'destructive', title: 'Could not update rates', description: apiError(e) });
    } finally {
      setSaving(false);
    }
  };

  return (
    <Dialog open={open} onOpenChange={onOpenChange}>
      <DialogContent className="max-w-md">
        <DialogHeader>
          <DialogTitle>Edit batch rates</DialogTitle>
        </DialogHeader>
        <div className="space-y-3 text-sm">
          <div>
            <div className="font-medium">{batch.medicine_name}</div>
            <div className="text-xs text-gray-500">
              Batch {batch.batch_number}
              {scf > 1 ? ` · ${scf} tabs/strip · rates are per strip` : ''}
            </div>
          </div>
          <div className="grid grid-cols-3 gap-2">
            {FIELDS.map(({ key, label }) => (
              <div key={key} className="space-y-1">
                <Label htmlFor={`batch-rate-${key}`}>{label} (₹)</Label>
                <Input
                  id={`batch-rate-${key}`}
                  type="number"
                  min="0"
                  step="0.01"
                  className={pharmacyNoSpinInputClass}
                  value={values[key]}
                  onChange={(e) => setValues((v) => ({ ...v, [key]: e.target.value }))}
                />
                <div className="text-[10px] text-gray-400">was ₹{formatMoney(batch[key] || 0)}</div>
              </div>
            ))}
          </div>
          {invalid.length > 0 && (
            <p className="text-xs text-red-600">
              {invalid.map((f) => f.label).join(', ')} must be 0 or more.
            </p>
          )}
          {aboveMrp.length > 0 && (
            <p className="text-xs text-amber-700">
              {aboveMrp.join(' and ')} above MRP ₹{formatMoney(mrp)} — you can still save.
            </p>
          )}
          <p className="text-[11px] text-gray-500">
            Leave Rate A / Rate B at 0 to use the medicine master rate.
            Only future sales are affected; existing bills keep their rates.
          </p>
          <div className="space-y-1">
            <Label htmlFor="batch-rate-reason">Reason (required)</Label>
            <Textarea
              id="batch-rate-reason"
              rows={2}
              maxLength={500}
              placeholder="e.g. supplier price revision"
              value={reason}
              onChange={(e) => setReason(e.target.value)}
            />
            {reason !== '' && !reasonOk && (
              <p className="text-xs text-red-600">At least 3 characters.</p>
            )}
          </div>
        </div>
        <DialogFooter>
          <Button type="button" variant="outline" onClick={() => onOpenChange(false)} disabled={saving}>
            Cancel
          </Button>
          <Button type="button" onClick={save} disabled={!canSave}>
            {saving ? 'Saving…' : 'Save rates'}
          </Button>
        </DialogFooter>
      </DialogContent>
    </Dialog>
  );
}
