import React, { useEffect, useState } from 'react';
import axios from 'axios';
import { Dialog, DialogContent, DialogFooter, DialogHeader, DialogTitle } from '../ui/dialog';
import { Button } from '../ui/button';
import { Input } from '../ui/input';
import { Label } from '../ui/label';
import { useToast } from '../../hooks/use-toast';
import {
  formatMoney,
  lineCatalogStripRate,
  lineOverrideStripRate,
  linePricingSource,
  pharmacyNoSpinInputClass,
  roundMoney,
  supportsStripSale,
  unitsPerStrip,
} from '../../utils/pharmacyUnits';

/** Roles that may change a medicine's sale rate (batch or per-sale). */
export const RATE_ADJUST_ROLES = ['pharmacy_admin', 'hospital_admin', 'super_admin'];

/** Patch that clears a line's override (and any admin approval). */
export const RATE_OVERRIDE_RESET = {
  override_strip_rate: null,
  rate_override_reason: '',
  rate_override_approval: null,
  rate_override_approved_by: null,
  rate_override_approval_batch_id: null,
};

function apiError(e) {
  const d = e?.response?.data?.detail;
  if (typeof d === 'string') return d;
  if (Array.isArray(d) && d.length) return d.map((x) => x?.msg || String(x)).join('; ');
  return e?.message || 'Request failed';
}

/**
 * Per-sale strip/sheet rate override for one POS line. Applies to this sale
 * only; the tab rate is derived as strip rate ÷ tabs per strip.
 *
 * requireApproval — the seller is not a rate-adjust admin: the dialog asks for
 * an approving admin's username + password and a reason, and calls
 * POST /api/pharmacy/rate-override/approve. Only on success is the override
 * applied, together with the single-use approval token.
 *
 * onApply(patch) — patch has override_strip_rate (null to reset),
 * rate_override_reason and, for approved changes, rate_override_approval,
 * rate_override_approved_by, rate_override_approval_batch_id.
 */
export default function SaleRateOverrideDialog({
  open, line, onOpenChange, onApply, requireApproval = false, storeId = null,
}) {
  const { toast } = useToast();
  const [value, setValue] = useState('');
  const [reason, setReason] = useState('');
  const [adminUser, setAdminUser] = useState('');
  const [adminPass, setAdminPass] = useState('');
  const [busy, setBusy] = useState(false);

  useEffect(() => {
    if (!open || !line) return;
    const current = lineOverrideStripRate(line);
    setValue(current != null ? String(current) : String(lineCatalogStripRate(line) || ''));
    setReason(line.rate_override_reason || '');
    setAdminUser('');
    setAdminPass('');
    setBusy(false);
  }, [open, line]);

  if (!line) return null;
  const src = linePricingSource(line);
  const scf = unitsPerStrip(src);
  const stripMode = supportsStripSale(src);
  const catalog = lineCatalogStripRate(line);
  const mrp = parseFloat(src.mrp) || 0;
  const parsed = value === '' ? NaN : parseFloat(value);
  const valid = Number.isFinite(parsed) && parsed > 0;
  const rounded = valid ? roundMoney(parsed) : 0;
  const aboveMrp = valid && mrp > 0 && rounded > mrp + 0.004;
  const sameAsCatalog = valid && Math.abs(rounded - catalog) <= 0.004;
  const unitLabel = stripMode ? 'strip/sheet' : 'unit';
  // A sale being edited may re-send the override already saved on it without
  // a fresh approval (the backend keeps the original approver).
  const storedRate = parseFloat(line.stored_override_strip_rate);
  const isStoredRate = valid && Number.isFinite(storedRate)
    && Math.abs(rounded - roundMoney(storedRate)) <= 0.004;
  const needsApproval = requireApproval && valid && !sameAsCatalog && !isStoredRate;
  const reasonOk = !needsApproval || reason.trim().length >= 3;
  const credsOk = !needsApproval || (adminUser.trim() && adminPass);
  const canSubmit = valid && reasonOk && credsOk && !busy;

  const apply = async () => {
    if (!canSubmit) return;
    if (sameAsCatalog) {
      onApply({ ...RATE_OVERRIDE_RESET });
      return;
    }
    if (!needsApproval) {
      onApply({
        override_strip_rate: rounded,
        rate_override_reason: reason.trim(),
        rate_override_approval: null,
        rate_override_approved_by: isStoredRate
          ? (line.stored_override_approved_by || null) : null,
        rate_override_approval_batch_id: null,
      });
      return;
    }
    const batchId = line.batch_id || null;
    setBusy(true);
    try {
      const r = await axios.post('/api/pharmacy/rate-override/approve', {
        approver_username: adminUser.trim(),
        approver_password: adminPass,
        medicine_id: line.medicine?.id,
        batch_id: batchId,
        strip_rate: rounded,
        rate_tier: line.rate_tier || 'A',
        reason: reason.trim(),
        ...(storeId ? { store_id: storeId } : {}),
      });
      const d = r.data || {};
      setAdminPass('');
      toast({ title: 'Rate change approved', description: `Approved by ${d.approver_name}` });
      onApply({
        override_strip_rate: rounded,
        rate_override_reason: reason.trim(),
        rate_override_approval: d.approval_token,
        rate_override_approved_by: d.approver_name || adminUser.trim(),
        rate_override_approval_batch_id: batchId,
      });
    } catch (e) {
      setAdminPass('');
      toast({ variant: 'destructive', title: 'Approval failed', description: apiError(e) });
    } finally {
      setBusy(false);
    }
  };

  return (
    <Dialog open={open} onOpenChange={onOpenChange}>
      <DialogContent className="max-w-sm">
        <DialogHeader>
          <DialogTitle>Change rate for this sale</DialogTitle>
        </DialogHeader>
        <div className="space-y-3 text-sm">
          <div>
            <div className="font-medium">{line.medicine?.name}</div>
            <div className="text-xs text-gray-500">
              Rate {line.rate_tier || 'A'}: ₹{formatMoney(catalog)} per {unitLabel}
              {mrp > 0 && <> · MRP ₹{formatMoney(mrp)}</>}
            </div>
          </div>
          <div className="space-y-1">
            <Label htmlFor="sale-rate-override">New rate per {unitLabel} (₹)</Label>
            <Input
              id="sale-rate-override"
              type="number"
              min="0"
              step="0.01"
              autoFocus
              className={pharmacyNoSpinInputClass}
              value={value}
              onChange={(e) => setValue(e.target.value)}
              onKeyDown={(e) => { if (e.key === 'Enter' && !needsApproval) { e.preventDefault(); apply(); } }}
            />
            {valid && stripMode && (
              <p className="text-xs text-gray-500">
                Tab rate ₹{formatMoney(rounded / scf)} ({scf} tabs/strip)
              </p>
            )}
            {value !== '' && !valid && (
              <p className="text-xs text-red-600">Enter a rate greater than 0</p>
            )}
            {aboveMrp && (
              <p className="text-xs text-amber-700">Above MRP ₹{formatMoney(mrp)} — check before saving.</p>
            )}
          </div>
          <div className="space-y-1">
            <Label htmlFor="sale-rate-reason">
              Reason {needsApproval ? <span className="text-red-600">*</span> : '(optional)'}
            </Label>
            <Input
              id="sale-rate-reason"
              maxLength={300}
              placeholder="e.g. staff discount, price match"
              value={reason}
              onChange={(e) => setReason(e.target.value)}
            />
          </div>
          {needsApproval && (
            <div className="space-y-2 rounded-md border border-amber-200 bg-amber-50/60 p-2">
              <p className="text-xs text-amber-800">
                An admin (pharmacy admin, hospital admin or super admin) must approve this change.
              </p>
              <div className="space-y-1">
                <Label htmlFor="sale-rate-admin-user">Approving admin username</Label>
                <Input
                  id="sale-rate-admin-user"
                  autoComplete="off"
                  value={adminUser}
                  onChange={(e) => setAdminUser(e.target.value)}
                />
              </div>
              <div className="space-y-1">
                <Label htmlFor="sale-rate-admin-pass">Admin password</Label>
                <Input
                  id="sale-rate-admin-pass"
                  type="password"
                  autoComplete="new-password"
                  value={adminPass}
                  onChange={(e) => setAdminPass(e.target.value)}
                  onKeyDown={(e) => { if (e.key === 'Enter') { e.preventDefault(); apply(); } }}
                />
              </div>
            </div>
          )}
          <p className="text-xs text-gray-500">
            Applies to this sale only. The batch rate is not changed. Recorded in the audit log.
          </p>
        </div>
        <DialogFooter className="gap-2">
          {lineOverrideStripRate(line) != null && (
            <Button
              type="button"
              variant="ghost"
              onClick={() => onApply({ ...RATE_OVERRIDE_RESET })}
            >
              Reset to catalog
            </Button>
          )}
          <Button type="button" variant="outline" onClick={() => onOpenChange(false)}>Cancel</Button>
          <Button type="button" onClick={apply} disabled={!canSubmit}>
            {needsApproval ? (busy ? 'Checking…' : 'Approve & apply') : 'Apply'}
          </Button>
        </DialogFooter>
      </DialogContent>
    </Dialog>
  );
}
