import React from 'react';
import { Input } from '../ui/input';
import { Label } from '../ui/label';
import { Select, SelectContent, SelectItem, SelectTrigger, SelectValue } from '../ui/select';
import {
  ACROSS_CHOICES, AVERY_3X8, LABEL_CODE_OPTIONS, LABEL_DPI_OPTIONS, LABEL_SIZES,
  applyThermalRollLayout, isThermal, labelWidthWarning, normalizeLabelDpi,
} from '../../utils/labelPrintLayout';

function NumberField({ label, value, onChange, hint, ...props }) {
  const id = React.useId();
  return (
    <div>
      <Label htmlFor={id} className="text-xs">{label}</Label>
      <Input
        id={id}
        className="h-8 bg-white"
        type="number"
        step="0.5"
        value={value ?? ''}
        onChange={(e) => onChange(e.target.value === '' ? '' : Number(e.target.value))}
        {...props}
      />
      {hint && <p className="mt-0.5 text-[11px] text-muted-foreground">{hint}</p>}
    </div>
  );
}

function Choice({ label, value, onChange, options }) {
  return (
    <div>
      <Label className="text-xs">{label}</Label>
      <Select value={value} onValueChange={onChange}>
        <SelectTrigger className="h-8 bg-white" aria-label={label}><SelectValue /></SelectTrigger>
        <SelectContent>
          {options.map((o) => <SelectItem key={o.value} value={o.value}>{o.label}</SelectItem>)}
        </SelectContent>
      </Select>
    </div>
  );
}

const SIZE_OPTIONS = [
  ...LABEL_SIZES.map((s) => ({
    value: s.key,
    label: `${s.width_mm} × ${s.height_mm} mm${s.note ? ` (${s.note})` : ''}`,
  })),
  { value: 'avery', label: 'A4 sticker sheet (3 × 8)' },
  { value: 'custom', label: 'Custom size' },
];

/**
 * Sticker size, how many sit side by side, and (folded away) printer tuning.
 * The same controls everywhere a label size can be set.
 */
export default function LabelSizeControls({ layout, onChange }) {
  const thermal = isThermal(layout);
  const across = Math.max(1, Number(layout.labels_per_row) || 1);
  const patch = (next) => onChange(applyThermalRollLayout({ ...layout, ...next }));

  const widthWarning = labelWidthWarning(layout);
  const match = LABEL_SIZES.find((s) => s.width_mm === Number(layout.width_mm) && s.height_mm === Number(layout.height_mm));
  const [custom, setCustom] = React.useState(false);
  const size = !thermal ? 'avery' : (custom || !match ? 'custom' : match.key);

  const chooseSize = (key) => {
    setCustom(key === 'custom');
    if (key === 'custom') {
      if (!thermal) patch({ sheet_mode: 'thermal', labels_per_row: 1, labels_per_column: 1 });
      return;
    }
    if (key === 'avery') {
      patch(AVERY_3X8);
      return;
    }
    const { width_mm, height_mm } = LABEL_SIZES.find((s) => s.key === key);
    patch({
      width_mm,
      height_mm,
      ...(thermal ? {} : { sheet_mode: 'thermal', labels_per_row: 1, labels_per_column: 1 }),
    });
  };

  return (
    <div className="space-y-3">
      <div className="grid grid-cols-2 gap-3 sm:grid-cols-4">
        <div className="col-span-2">
          <Choice label="Sticker size" value={size} onChange={chooseSize} options={SIZE_OPTIONS} />
        </div>
        {(size === 'custom' || !thermal) && (
          <>
            <NumberField label="One sticker: width (mm)" min={15} max={150} value={layout.width_mm} onChange={(v) => patch({ width_mm: v })} />
            <NumberField label="Height (mm)" min={10} max={150} value={layout.height_mm} onChange={(v) => patch({ height_mm: v })} />
          </>
        )}
        {thermal && (
          <div className="col-span-2">
            <Label className="text-xs">Stickers side by side</Label>
            <div role="radiogroup" aria-label="Stickers side by side" className="flex h-8 overflow-hidden rounded-md border bg-white">
              {ACROSS_CHOICES.map((n) => (
                <button
                  key={n}
                  type="button"
                  role="radio"
                  aria-checked={across === n}
                  onClick={() => patch({ labels_per_row: n, labels_per_column: 1 })}
                  className={`flex-1 border-r text-sm last:border-r-0 ${across === n ? 'bg-blue-600 text-white' : 'hover:bg-slate-100'}`}
                >
                  {n}
                </button>
              ))}
            </div>
          </div>
        )}
        {!thermal && (
          <>
            <NumberField label="Stickers per row" step="1" min={1} max={10} value={layout.labels_per_row} onChange={(v) => patch({ labels_per_row: v })} />
            <NumberField label="Rows per sheet" step="1" min={1} max={10} value={layout.labels_per_column} onChange={(v) => patch({ labels_per_column: v })} />
          </>
        )}
      </div>
      {widthWarning && (
        <p className="rounded-md border border-amber-200 bg-amber-50 px-3 py-2 text-xs text-amber-900">{widthWarning}</p>
      )}
      <details className="text-sm">
        <summary className="cursor-pointer select-none text-xs font-medium text-muted-foreground hover:text-foreground">
          Printer and alignment
        </summary>
        <div className="mt-2 grid grid-cols-2 gap-3 sm:grid-cols-4">
          <NumberField label="Gap between stickers (mm)" min={0} value={layout.gutter_mm} onChange={(v) => patch({ gutter_mm: v })} />
          <Choice label="Printer resolution" value={String(normalizeLabelDpi(layout.dpi))} onChange={(v) => patch({ dpi: Number(v) })} options={LABEL_DPI_OPTIONS} />
          <Choice label="Code" value={layout.code_type || 'auto'} onChange={(v) => patch({ code_type: v })} options={LABEL_CODE_OPTIONS} />
          {thermal && (
            <NumberField label="Backing paper width (mm)" min={0} value={layout.roll_width_mm || ''} placeholder="Auto" onChange={(v) => patch({ roll_width_mm: v || 0 })} />
          )}
          <NumberField label="Move right (mm)" min={-10} max={10} value={layout.offset_x_mm ?? 0} onChange={(v) => patch({ offset_x_mm: v })} hint="Minus moves left" />
          <NumberField label="Move down (mm)" min={-10} max={10} value={layout.offset_y_mm ?? 0} onChange={(v) => patch({ offset_y_mm: v })} hint="Minus moves up" />
          <NumberField label={thermal ? 'Inner margin left (mm)' : 'Sheet margin left (mm)'} min={0} value={layout.margin_left_mm} onChange={(v) => patch({ margin_left_mm: v })} />
          <NumberField label={thermal ? 'Inner margin top (mm)' : 'Sheet margin top (mm)'} min={0} value={layout.margin_top_mm} onChange={(v) => patch({ margin_top_mm: v })} />
          {!thermal && (
            <>
              <NumberField label="Sheet width (mm)" value={layout.sheet_width_mm} onChange={(v) => patch({ sheet_width_mm: v })} />
              <NumberField label="Sheet height (mm)" value={layout.sheet_height_mm} onChange={(v) => patch({ sheet_height_mm: v })} />
            </>
          )}
        </div>
      </details>
    </div>
  );
}
