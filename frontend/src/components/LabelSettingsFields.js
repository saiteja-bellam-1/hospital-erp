import React from 'react';
import { Ruler } from 'lucide-react';
import { Button } from './ui/button';
import { Input } from './ui/input';
import { Label } from './ui/label';
import LabelSizeControls from './labels/LabelSizeControls';
import { fetchPrintable, printPayload } from '../utils/printPdf';
import { isThermal, labelLayoutProblem, labelPaperSizeText, layoutToQueryParams } from '../utils/labelPrintLayout';

/** Print one calibration sticker in every slot of the row. */
export async function printTestLabel(layout, labelKind) {
  const format = isThermal(layout) ? 'html' : 'pdf';
  await printPayload(await fetchPrintable({
    path: `/api/hospital/print-settings/test-label.${format}`,
    params: { ...layoutToQueryParams(layout), label_kind: labelKind },
  }));
}

function LabelSettingsFields({ title, settings, onChange, showLabName = false, labelKind = 'pharmacy' }) {
  const [error, setError] = React.useState('');
  const problem = labelLayoutProblem(settings);

  const test = async () => {
    setError('');
    try {
      await printTestLabel(settings, labelKind);
    } catch (err) {
      setError(err.message);
    }
  };

  return (
    <div className="space-y-3 rounded-lg border p-4">
      <div className="flex flex-wrap items-start justify-between gap-2">
        <div>
          <h3 className="text-sm font-semibold">{title}</h3>
          <p className="mt-0.5 text-xs text-muted-foreground">
            Paper size to set in the printer: <span className="font-mono">{labelPaperSizeText(settings)}</span>
          </p>
        </div>
        <Button type="button" variant="outline" size="sm" onClick={test} disabled={Boolean(problem)}>
          <Ruler className="mr-1 h-4 w-4" /> Print test stickers
        </Button>
      </div>
      <LabelSizeControls layout={settings} onChange={onChange} />
      {showLabName && (
        <div className="max-w-sm">
          <Label className="text-xs">Lab name on the sticker (optional)</Label>
          <Input className="h-8" value={settings.lab_name_override || ''}
            onChange={(e) => onChange({ ...settings, lab_name_override: e.target.value || null })} />
        </div>
      )}
      {(problem || error) && <p role="alert" className="text-sm text-red-600">{problem || error}</p>}
    </div>
  );
}

export default LabelSettingsFields;
