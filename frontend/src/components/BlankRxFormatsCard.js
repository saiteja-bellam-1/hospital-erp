import React from 'react';
import { Eye, Plus, Trash2 } from 'lucide-react';
import { Button } from './ui/button';
import { Card, CardContent, CardHeader, CardTitle } from './ui/card';
import { Input } from './ui/input';

/** Error text for a list of blank Rx formats, or '' when it can be saved. */
export function blankRxFormatsError(formats) {
  const names = formats.map((f) => (f.name || '').trim().toLowerCase());
  if (names.some((n) => !n)) return 'Give every blank Rx format a name.';
  if (new Set(names).size !== names.length) return 'Blank Rx format names must be different.';
  return '';
}

/** Customisations → Prescription: the blank Rx choices reception can print. */
export default function BlankRxFormatsCard({ formats, sections, max = 8, vitalsAreaRemoved, onChange, onPreview }) {
  const update = (idx, patch) => onChange(formats.map((f, i) => (i === idx ? { ...f, ...patch } : f)));

  const add = () => {
    const ids = new Set(formats.map((f) => f.id));
    let n = 1;
    while (ids.has(`format_${n}`)) n += 1;
    onChange([...formats, {
      id: `format_${n}`,
      name: '',
      sections: Object.fromEntries(sections.map((s) => [s.key, s.key === 'patient_details'])),
    }]);
  };

  return (
    <Card>
      <CardHeader>
        <CardTitle className="text-lg">Blank Rx formats</CardTitle>
      </CardHeader>
      <CardContent className="space-y-4">
        <p className="text-sm text-muted-foreground">
          Reception picks one of these when printing a blank Rx. The letterhead follows the Letterhead tab.
          Blocks turned off for all prescriptions under Sections stay off here too.
        </p>
        {vitalsAreaRemoved ? (
          <p className="text-xs text-amber-700">
            The vitals print mode above is set to Remove area, so vitals and the lab tests heading do not print on any blank Rx.
          </p>
        ) : null}

        {formats.map((format, idx) => (
          <div key={format.id} className="rounded-lg border p-3 space-y-3">
            <div className="flex flex-wrap items-center gap-2">
              <Input
                className="h-9 w-64"
                value={format.name}
                maxLength={40}
                placeholder="Format name"
                aria-label={`Blank Rx format ${idx + 1} name`}
                onChange={(e) => update(idx, { name: e.target.value })}
              />
              <Button type="button" variant="secondary" size="sm" onClick={() => onPreview(format)}>
                <Eye className="h-4 w-4 mr-2" /> Preview
              </Button>
              <Button
                type="button"
                variant="ghost"
                size="sm"
                disabled={formats.length <= 1}
                aria-label={`Remove ${format.name || 'format'}`}
                onClick={() => onChange(formats.filter((_, i) => i !== idx))}
              >
                <Trash2 className="h-4 w-4 text-red-500" />
              </Button>
            </div>
            <div className="grid gap-2 sm:grid-cols-2 lg:grid-cols-3">
              {sections.map((section) => (
                <label key={section.key} className="flex items-center gap-2 text-sm cursor-pointer">
                  <input
                    type="checkbox"
                    className="h-4 w-4 shrink-0"
                    checked={format.sections?.[section.key] === true}
                    onChange={(e) => update(idx, {
                      sections: { ...format.sections, [section.key]: e.target.checked },
                    })}
                  />
                  {section.label}
                </label>
              ))}
            </div>
          </div>
        ))}

        <Button type="button" variant="outline" size="sm" onClick={add} disabled={formats.length >= max}>
          <Plus className="h-4 w-4 mr-2" /> Add format
        </Button>
      </CardContent>
    </Card>
  );
}
