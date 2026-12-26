import React, { useCallback, useEffect, useState } from 'react';
import axios from 'axios';
import { Loader2 } from 'lucide-react';
import { Button } from '../../../components/ui/button';
import {
  Dialog, DialogContent, DialogFooter, DialogHeader, DialogTitle,
} from '../../../components/ui/dialog';
import { useToast } from '../../../hooks/use-toast';
import CaseSheetClinicalFields, {
  CASE_SHEET_FIELD_KEYS, EMPTY_CASE_SHEET, missingCaseSheetFields,
} from './CaseSheetClinicalFields';

const errorText = (err, fallback) => (
  typeof err.response?.data?.detail === 'string' ? err.response.data.detail : fallback
);

const toForm = (data) => Object.fromEntries(
  CASE_SHEET_FIELD_KEYS.map((key) => [key, data?.[key] || '']),
);

/**
 * Case sheet editor for an admitted patient, used by doctors and nurses from
 * Operations → Docs and from their ward screens. Partial saves are allowed.
 */
const CaseSheetEditorDialog = ({
  open, onClose, admissionId, admissionLabel = '', onSaved,
}) => {
  const { toast } = useToast();
  const [saved, setSaved] = useState(null);
  const [form, setForm] = useState(EMPTY_CASE_SHEET);
  const [loadError, setLoadError] = useState('');
  const [saving, setSaving] = useState(false);

  useEffect(() => {
    if (!open || !admissionId) return undefined;
    let alive = true;
    setSaved(null);
    setLoadError('');
    setForm(EMPTY_CASE_SHEET);
    axios.get(`/api/inpatient/admissions/${admissionId}/admission-case-sheet`)
      .then((res) => {
        if (!alive) return;
        setSaved(res.data);
        setForm(toForm(res.data));
      })
      .catch((err) => { if (alive) setLoadError(errorText(err, 'Could not load the case sheet.')); });
    return () => { alive = false; };
  }, [open, admissionId]);

  const save = useCallback(async () => {
    // Send only what this user changed, so a doctor and a nurse working on
    // the same case sheet do not overwrite each other's fields. Before the
    // first save, the prefilled chief complaint also has to be stored.
    const before = toForm(saved);
    const changes = {};
    CASE_SHEET_FIELD_KEYS.forEach((key) => {
      const value = form[key].trim();
      if (value !== before[key].trim() || (!saved.summary_id && value)) changes[key] = value || null;
    });
    if (!Object.keys(changes).length) {
      onClose?.();
      return;
    }
    setSaving(true);
    try {
      const res = await axios.put(
        `/api/inpatient/admissions/${admissionId}/admission-case-sheet`, changes,
      );
      const missing = missingCaseSheetFields(res.data);
      toast({
        title: 'Case sheet saved',
        description: missing.length ? `Still to fill: ${missing.join(', ')}.` : undefined,
      });
      onSaved?.(res.data);
      onClose?.();
    } catch (err) {
      toast({
        variant: 'destructive',
        title: 'Case sheet not saved',
        description: errorText(err, 'Please try again.'),
      });
    } finally {
      setSaving(false);
    }
  }, [admissionId, form, onClose, onSaved, saved, toast]);

  const locked = !!saved?.locked_reason;

  return (
    <Dialog open={open} onOpenChange={(next) => { if (!next && !saving) onClose?.(); }}>
      <DialogContent
        className="max-w-2xl max-h-[90vh] overflow-y-auto"
        onInteractOutside={(e) => e.preventDefault()}
      >
        <DialogHeader>
          <DialogTitle>Case Sheet{admissionLabel ? ` — ${admissionLabel}` : ''}</DialogTitle>
        </DialogHeader>
        {loadError ? (
          <p className="text-sm text-red-600">{loadError}</p>
        ) : !saved ? (
          <div className="flex justify-center py-10"><Loader2 className="h-6 w-6 animate-spin text-gray-400" /></div>
        ) : (
          <>
            {locked ? (
              <div className="rounded border border-amber-200 bg-amber-50 px-3 py-2 text-sm text-amber-900">
                {saved.locked_reason}
              </div>
            ) : (
              <p className="text-xs text-gray-500">
                Fields marked <span className="text-red-600">*</span> complete the case sheet. You can save now and
                finish later. These details also print on the discharge summary.
              </p>
            )}
            <CaseSheetClinicalFields
              values={form}
              onChange={(patch) => setForm((prev) => ({ ...prev, ...patch }))}
              disabled={locked || saving}
              markRequired
            />
          </>
        )}
        <DialogFooter>
          <Button variant="outline" onClick={onClose} disabled={saving}>{locked ? 'Close' : 'Cancel'}</Button>
          {saved && !locked && (
            <Button onClick={save} disabled={saving}>
              {saving && <Loader2 className="h-4 w-4 mr-1 animate-spin" />} Save case sheet
            </Button>
          )}
        </DialogFooter>
      </DialogContent>
    </Dialog>
  );
};

export default CaseSheetEditorDialog;
