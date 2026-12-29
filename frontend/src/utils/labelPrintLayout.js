/**
 * Sticker sizes and roll layout shared by every label dialog and the settings pages.
 * Hospital customisation sizes are the seed (one saved size per label kind).
 */

/** Common stock. Across is chosen separately: the same sticker is sold 1–4 across. */
export const LABEL_SIZES = [
  { key: '25x15', width_mm: 25, height_mm: 15, note: 'very small, QR code' },
  { key: '33x15', width_mm: 33, height_mm: 15 },
  { key: '34x20', width_mm: 34, height_mm: 20 },
  { key: '38x25', width_mm: 38, height_mm: 25 },
  { key: '40x30', width_mm: 40, height_mm: 30 },
  { key: '50x25', width_mm: 50, height_mm: 25 },
  { key: '50x30', width_mm: 50, height_mm: 30 },
  { key: '70x40', width_mm: 70, height_mm: 40 },
  { key: '75x50', width_mm: 75, height_mm: 50 },
  { key: '100x50', width_mm: 100, height_mm: 50 },
];

export const AVERY_3X8 = {
  width_mm: 66, height_mm: 25.4, labels_per_row: 3, labels_per_column: 8,
  sheet_mode: 'avery', sheet_width_mm: 210, sheet_height_mm: 297,
};

export const ACROSS_CHOICES = [1, 2, 3, 4];

export const LABEL_DPI_OPTIONS = [
  { value: '203', label: '203 dpi (standard)' },
  { value: '300', label: '300 dpi' },
  { value: '600', label: '600 dpi' },
];

export const LABEL_CODE_OPTIONS = [
  { value: 'auto', label: 'Automatic' },
  { value: 'bars', label: 'Barcode only' },
  { value: 'qr', label: 'QR code' },
];

export function normalizeLabelDpi(value) {
  const n = Number(value) || 203;
  return [203, 300, 600].reduce((best, c) => (Math.abs(c - n) < Math.abs(best - n) ? c : best), 203);
}

const BASE = {
  labels_per_row: 1, labels_per_column: 1, gutter_mm: 2, sheet_mode: 'thermal',
  margin_top_mm: 2, margin_left_mm: 2, sheet_width_mm: 210, sheet_height_mm: 297, dpi: 203,
  roll_width_mm: 0, offset_x_mm: 0, offset_y_mm: 0, code_type: 'auto',
};

const DEFAULTS_BY_KIND = {
  lab: { ...BASE, width_mm: 50, height_mm: 30 },
  pharmacy: { ...BASE, width_mm: 38, height_mm: 25 },
  patient_file: { ...BASE, width_mm: 70, height_mm: 40 },
};

const SETTINGS_KEYS = {
  lab: 'lab_label_settings',
  patient_file: 'patient_file_label_settings',
  pharmacy: 'pharmacy_label_settings',
};

export const labelSettingsKey = (kind) => SETTINGS_KEYS[kind] || SETTINGS_KEYS.pharmacy;

export const isThermal = (layout) => (layout?.sheet_mode || 'thermal') === 'thermal';

/** Thermal rolls: stickers only sit side by side (one peel row). */
export function applyThermalRollLayout(settings) {
  const s = { ...(settings || {}) };
  if (!isThermal(s)) return s;
  const row = Math.max(1, Number(s.labels_per_row) || 1);
  const col = Math.max(1, Number(s.labels_per_column) || 1);
  return { ...s, labels_per_row: row === 1 ? col : row, labels_per_column: 1 };
}

/** Dialog layout from the hospital size saved for this label kind. */
export function seedLabelPrintLayout(kind, printSettings) {
  return applyThermalRollLayout({
    ...(DEFAULTS_BY_KIND[kind] || DEFAULTS_BY_KIND.pharmacy),
    ...(printSettings?.[labelSettingsKey(kind)] || {}),
  });
}

const num = (value, fallback = 0) => {
  const n = Number(value);
  return Number.isFinite(n) ? n : fallback;
};

/** Query params for the label endpoints (layout fields only). */
export function layoutToQueryParams(layout) {
  const s = applyThermalRollLayout(layout);
  const params = {
    width_mm: num(s.width_mm),
    height_mm: num(s.height_mm),
    labels_per_row: Math.max(1, num(s.labels_per_row, 1)),
    labels_per_column: Math.max(1, num(s.labels_per_column, 1)),
    gutter_mm: num(s.gutter_mm),
    sheet_mode: s.sheet_mode || 'thermal',
    margin_top_mm: num(s.margin_top_mm),
    margin_left_mm: num(s.margin_left_mm),
    dpi: normalizeLabelDpi(s.dpi),
    roll_width_mm: num(s.roll_width_mm),
    offset_x_mm: num(s.offset_x_mm),
    offset_y_mm: num(s.offset_y_mm),
    code_type: s.code_type || 'auto',
  };
  if (params.sheet_mode === 'avery') {
    params.sheet_width_mm = num(s.sheet_width_mm, 210) || 210;
    params.sheet_height_mm = num(s.sheet_height_mm, 297) || 297;
  }
  return params;
}

/** Size to choose in the printer driver. */
export function labelPaperSize(layout) {
  const p = layoutToQueryParams(layout);
  if (p.sheet_mode === 'avery') return { width_mm: p.sheet_width_mm, height_mm: p.sheet_height_mm };
  const row = p.labels_per_row * p.width_mm + (p.labels_per_row - 1) * p.gutter_mm;
  return { width_mm: Math.max(row, p.roll_width_mm), height_mm: p.height_mm };
}

export function labelPaperSizeText(layout) {
  const { width_mm: w, height_mm: h } = labelPaperSize(layout);
  return `${Math.round(w * 10) / 10} × ${Math.round(h * 10) / 10} mm`;
}

/** Hint when the row is too wide for a label printer, usually a roll width typed as the sticker width. */
export function labelWidthWarning(layout) {
  if (!isThermal(layout) || Number(layout.labels_per_row) < 2) return '';
  const { width_mm: w } = labelPaperSize(layout);
  if (w <= 120) return '';
  return `This row is ${Math.round(w)} mm wide, but most label printers stop at about 104 mm. `
    + 'Enter the width of one sticker, not of the whole roll.';
}

/** Problem that stops a preview, or ''. Mirrors the limits in pdf_settings.py. */
export function labelLayoutProblem(layout) {
  const w = num(layout.width_mm);
  const h = num(layout.height_mm);
  if (w < 15 || w > 150) return 'Sticker width must be between 15 and 150 mm.';
  if (h < 10 || h > 150) return 'Sticker height must be between 10 and 150 mm.';
  return '';
}
