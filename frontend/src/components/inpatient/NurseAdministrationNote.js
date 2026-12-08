import React from 'react';
import { Label } from '../ui/label';
import { Textarea } from '../ui/textarea';

/** Optional directions a prescriber writes for the nurse giving this medicine. */
export function NurseAdministrationNoteField({ value, onChange }) {
  return (
    <div>
      <Label className="text-[10px] text-gray-500">Note for nurses (optional)</Label>
      <Textarea
        rows={2}
        value={value || ''}
        onChange={(e) => onChange(e.target.value)}
        placeholder="How to give this medicine, e.g. dilute in 100 ml NS and infuse over 30 minutes"
      />
    </div>
  );
}

export default function NurseAdministrationNote({ note, className = '' }) {
  const text = String(note || '').trim();
  if (!text) return null;
  return (
    <div className={`rounded border border-amber-300 bg-amber-50 px-2 py-1 text-xs text-amber-950 whitespace-pre-wrap ${className}`}>
      <span className="font-semibold">Doctor&apos;s note: </span>
      {text}
    </div>
  );
}
