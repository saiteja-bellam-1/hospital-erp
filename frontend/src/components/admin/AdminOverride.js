import React, { useEffect, useMemo, useState } from 'react';
import axios from 'axios';
import { Pencil, Trash2, Loader2, ShieldAlert } from 'lucide-react';
import { useAuth } from '../../contexts/AuthContext';
import { Button } from '../ui/button';
import { Label } from '../ui/label';
import { Textarea } from '../ui/textarea';
import {
  Dialog, DialogContent, DialogHeader, DialogTitle, DialogDescription, DialogFooter,
} from '../ui/dialog';

/**
 * Super Admin / Hospital Admin edit + hard-delete overrides.
 *
 * Backend contract (see backend/app/utils/admin_override.py):
 *   PUT    /api/admin-override/<module>/<entity>/<id>   body { reason, ...changedFields }
 *   DELETE /api/admin-override/<module>/<entity>/<id>   body { reason }
 *
 * Typical use in a list row:
 *   const isOverrideAdmin = useIsOverrideAdmin();
 *   const [target, setTarget] = useState(null);   // { mode: 'edit'|'delete', row }
 *   ...
 *   <AdminRowActions onEdit={() => setTarget({ mode: 'edit', row })}
 *                    onDelete={() => setTarget({ mode: 'delete', row })} />
 *   <AdminReasonDialog
 *     open={!!target}
 *     mode={target?.mode}
 *     title="Delete deposit"
 *     description="This permanently removes the deposit and recalculates the bill."
 *     onCancel={() => setTarget(null)}
 *     onConfirm={async (reason) => {
 *       await adminOverrideDelete(`/api/admin-override/inpatient/deposits/${target.row.id}`, reason);
 *       setTarget(null); refresh();
 *     }}
 *   >
 *     {target?.mode === 'edit' && <...edit fields bound to local state...>}
 *   </AdminReasonDialog>
 */

const OVERRIDE_ROLES = ['super_admin', 'hospital_admin'];

export const userRoleList = (user) => {
  if (!user) return [];
  if (Array.isArray(user.roles) && user.roles.length) return user.roles;
  if (Array.isArray(user.role_names) && user.role_names.length) return user.role_names;
  if (typeof user.role === 'string') return [user.role];
  if (user.role?.name) return [user.role.name];
  return [];
};

/** True for super_admin / hospital_admin. */
export const useIsOverrideAdmin = () => {
  const { user } = useAuth();
  return useMemo(() => userRoleList(user).some((r) => OVERRIDE_ROLES.includes(r)), [user]);
};

export const adminOverrideUpdate = (url, reason, payload = {}) =>
  axios.put(url, { ...payload, reason });

export const adminOverrideDelete = (url, reason) =>
  axios.delete(url, { data: { reason } });

/** Human-readable message from an axios error (handles 422 arrays). */
export const overrideErrorMessage = (err, fallback = 'Action failed') => {
  const detail = err?.response?.data?.detail;
  if (typeof detail === 'string') return detail;
  if (Array.isArray(detail)) {
    return detail.map((d) => d?.msg || '').filter(Boolean).join('; ') || fallback;
  }
  if (detail?.message) return detail.message;
  return err?.message || fallback;
};

/** Edit / Delete icon buttons, rendered only for override admins. */
export const AdminRowActions = ({
  onEdit, onDelete, size = 'sm', className = '', editLabel = 'Edit', deleteLabel = 'Delete',
}) => {
  const isAdmin = useIsOverrideAdmin();
  if (!isAdmin || (!onEdit && !onDelete)) return null;
  return (
    <span className={`inline-flex items-center gap-1 ${className}`}>
      {onEdit && (
        <Button
          type="button" variant="ghost" size={size} title={`${editLabel} (admin)`}
          className="h-7 px-2 text-blue-700 hover:text-blue-800"
          onClick={(e) => { e.stopPropagation(); onEdit(); }}
        >
          <Pencil className="h-3.5 w-3.5" />
        </Button>
      )}
      {onDelete && (
        <Button
          type="button" variant="ghost" size={size} title={`${deleteLabel} (admin)`}
          className="h-7 px-2 text-red-600 hover:text-red-700"
          onClick={(e) => { e.stopPropagation(); onDelete(); }}
        >
          <Trash2 className="h-3.5 w-3.5" />
        </Button>
      )}
    </span>
  );
};

/**
 * Dialog that always asks for a reason. For edits, pass the edit fields as
 * children. `onConfirm(reason)` may be async; a thrown error is shown inline.
 */
export const AdminReasonDialog = ({
  open,
  mode = 'delete',             // 'edit' | 'delete'
  title,
  description,
  confirmLabel,
  onConfirm,
  onCancel,
  children,
  maxWidth = 'max-w-lg',
}) => {
  const [reason, setReason] = useState('');
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState('');

  useEffect(() => {
    if (open) { setReason(''); setError(''); setBusy(false); }
  }, [open]);

  const isDelete = mode === 'delete';
  const trimmed = reason.trim();

  const submit = async () => {
    if (trimmed.length < 3) { setError('Enter a reason (at least 3 characters).'); return; }
    setBusy(true);
    setError('');
    try {
      await onConfirm?.(trimmed);
    } catch (err) {
      setError(overrideErrorMessage(err));
    } finally {
      setBusy(false);
    }
  };

  return (
    <Dialog open={!!open} onOpenChange={(v) => { if (!v && !busy) onCancel?.(); }}>
      <DialogContent className={`${maxWidth} max-h-[90vh] overflow-y-auto`}>
        <DialogHeader>
          <DialogTitle className="flex items-center gap-2">
            <ShieldAlert className={`h-4 w-4 ${isDelete ? 'text-red-600' : 'text-blue-600'}`} />
            {title || (isDelete ? 'Delete record' : 'Edit record')}
          </DialogTitle>
          <DialogDescription>
            {description || (isDelete
              ? 'This permanently deletes the record. Linked bills and collections are recalculated.'
              : 'Admin edit. Linked bills and collections are recalculated.')}
          </DialogDescription>
        </DialogHeader>

        {children && <div className="space-y-3">{children}</div>}

        <div className="space-y-1">
          <Label>Reason <span className="text-red-600">*</span></Label>
          <Textarea
            rows={2}
            value={reason}
            onChange={(e) => setReason(e.target.value)}
            placeholder={isDelete ? 'Why is this being deleted?' : 'Why is this being changed?'}
          />
          <p className="text-xs text-gray-500">Recorded in the audit log with your name.</p>
        </div>

        {error && (
          <div className="text-sm text-red-700 bg-red-50 border border-red-200 rounded px-3 py-2">{error}</div>
        )}

        <DialogFooter>
          <Button variant="outline" onClick={onCancel} disabled={busy}>Cancel</Button>
          <Button
            variant={isDelete ? 'destructive' : 'default'}
            onClick={submit}
            disabled={busy || trimmed.length < 3}
          >
            {busy && <Loader2 className="h-4 w-4 mr-2 animate-spin" />}
            {confirmLabel || (isDelete ? 'Delete permanently' : 'Save changes')}
          </Button>
        </DialogFooter>
      </DialogContent>
    </Dialog>
  );
};
