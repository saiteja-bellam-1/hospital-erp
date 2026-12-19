/** Tablet/strip pricing for pharmacy POS — MRP & rates are per strip; tab = strip / tablets_per_strip.

 * When a sale/purchase line has a selected batch, batch MRP / Rate A / P-Rate /
 * qty-per-strip override the medicine master (zero/missing batch fields fall back).
 */

import { noSpinInputClass } from './inputStyles';

/** @deprecated Prefer noSpinInputClass from utils/inputStyles — kept for pharmacy call sites. */
export const pharmacyNoSpinInputClass = noSpinInputClass;

/** Show empty instead of 0 for cleaner pharmacy numeric fields. */
export function displayPharmacyNumericInput(val) {
  if (val === '' || val == null) return '';
  const n = parseFloat(val);
  if (Number.isNaN(n) || n === 0) return '';
  return String(val);
}

/** Round currency to 2 decimal places. */
export function roundMoney(value) {
  const n = parseFloat(value);
  if (!Number.isFinite(n)) return 0;
  return Math.round(n * 100) / 100;
}

/** Format a currency amount for display (2dp). */
export function formatMoney(value) {
  return roundMoney(value).toFixed(2);
}

/** Effective pricing source: batch fields win when set, else medicine master. */
export function pricingSource(medicine, batch = null) {
  const med = medicine || {};
  const b = batch || {};
  const batchRateA = parseFloat(b.rate_a) || 0;
  const batchMrp = parseFloat(b.mrp) || 0;
  const batchPr = parseFloat(b.purchase_rate) || 0;
  const batchScf = parseInt(b.strip_conversion_factor, 10) || 0;
  const batchRateB = parseFloat(b.rate_b) || 0;
  const medRateB = parseFloat(med.rate_b) || 0;
  return {
    rate_a: batchRateA > 0 ? batchRateA : (parseFloat(med.rate_a) || 0),
    rate_b: batchRateB > 0 ? batchRateB : medRateB,
    mrp: batchMrp > 0 ? batchMrp : (parseFloat(med.mrp) || 0),
    purchase_rate: batchPr > 0 ? batchPr : (parseFloat(med.purchase_rate) || 0),
    unit_price: parseFloat(med.unit_price) || 0,
    strip_conversion_factor: batchScf > 0
      ? batchScf
      : Math.max(1, parseInt(med.strip_conversion_factor, 10) || 1),
  };
}

/** Resolve pricing for a cart line (uses line.batch when present). */
export function linePricingSource(line) {
  return pricingSource(line?.medicine, line?.batch || null);
}

export function unitsPerStrip(source) {
  return Math.max(1, parseInt(source?.strip_conversion_factor, 10) || 1);
}

export function supportsStripSale(source) {
  return unitsPerStrip(source) > 1;
}

/** Strip/sheet sale rate (Rate A/B, then MRP). */
export function stripSaleRate(source, tier = 'A') {
  const src = source || {};
  let raw = tier === 'B'
    ? (src.rate_b || 0)
    : (src.rate_a || src.unit_price || 0);
  if (!raw || raw <= 0) raw = src.mrp || 0;
  if (!raw || raw <= 0) raw = src.unit_price || 0;
  return roundMoney(raw);
}

/** Per-tab price = strip rate ÷ tablets per strip. */
export function tabSaleRate(source, tier = 'A', stripRate = null) {
  const src = source || {};
  const sr = stripRate != null && stripRate > 0 ? stripRate : stripSaleRate(src, tier);
  if (!sr) return 0;
  return roundMoney(sr / unitsPerStrip(src));
}

export function combinedBaseQty(qtyTabs, qtyStrips, source) {
  return (parseFloat(qtyTabs) || 0) + (parseFloat(qtyStrips) || 0) * unitsPerStrip(source);
}

/** When tab qty ≥ strip size, roll whole strips into qty_strips and keep leftover tabs.
 *  e.g. 12 tabs with 10 tabs/strip → 1 strip + 2 tabs (exact multiples clear tabs). */
export function normalizeTabQtyToStrips(qtyTabs, qtyStrips, source) {
  const scf = unitsPerStrip(source);
  const tabs = parseFloat(qtyTabs) || 0;
  const strips = parseFloat(qtyStrips) || 0;
  if (scf <= 1 || tabs <= 0) {
    return { qty_tabs: tabs, qty_strips: strips };
  }
  // Float-safe whole strips: 10.0000001 / 10 should still count as 1.
  const whole = Math.floor(tabs / scf + 1e-9);
  if (whole <= 0) {
    return { qty_tabs: tabs, qty_strips: strips };
  }
  const rem = tabs - whole * scf;
  const leftover = Math.abs(rem) <= scf * 1e-9 ? 0 : rem;
  return { qty_tabs: leftover, qty_strips: strips + whole };
}

/** For the Qty Tab input: the tabs typed REPLACE the line's strip count instead of
 *  adding to it. 25 tabs (10/strip) → 2 strips + 5 tabs, however many strips the
 *  line had before. Fewer tabs than one strip only change the loose tabs and keep
 *  the strips (so editing the leftover "5" to "3" leaves the 2 strips alone). */
export function tabEntryToStrips(qtyTabs, qtyStrips, source) {
  const fromTabs = normalizeTabQtyToStrips(qtyTabs, 0, source);
  if ((parseFloat(fromTabs.qty_strips) || 0) > 0) return fromTabs;
  return { qty_tabs: fromTabs.qty_tabs, qty_strips: parseFloat(qtyStrips) || 0 };
}

/** Per-sale strip rate override on a POS line (admin roles), or null. */
export function lineOverrideStripRate(line) {
  const v = parseFloat(line?.override_strip_rate);
  return Number.isFinite(v) && v > 0 ? roundMoney(v) : null;
}

/** Catalog strip rate for a line (batch → medicine master), ignoring any override. */
export function lineCatalogStripRate(line) {
  return stripSaleRate(linePricingSource(line), line?.rate_tier);
}

/** Strip rate the line is charged at — the override when set, else catalog. */
export function lineStripRate(line) {
  return lineOverrideStripRate(line) ?? lineCatalogStripRate(line);
}

/** Gross before discount — strip-exact when tabs are full strips. */
export function lineGrossBeforeDiscount(line) {
  const src = linePricingSource(line);
  const normalized = normalizeTabQtyToStrips(line.qty_tabs, line.qty_strips, src);
  const stripR = lineStripRate(line);
  const tabR = tabSaleRate(src, line.rate_tier, stripR);
  return roundMoney(
    (parseFloat(normalized.qty_tabs) || 0) * tabR
    + (parseFloat(normalized.qty_strips) || 0) * stripR,
  );
}

export function calcLineSubtotal(line) {
  const base = lineGrossBeforeDiscount(line);
  return roundMoney(base * (1 - (parseFloat(line.discount_pct) || 0) / 100));
}

export function perTabFromMrp(medicine) {
  const mrp = parseFloat(medicine?.mrp) || 0;
  if (!mrp) return 0;
  return mrp / unitsPerStrip(medicine);
}

/** Cost per smallest unit (tab) — same as per-tab sale price from MRP. */
export function costPcsFromMrp(medicine) {
  const v = perTabFromMrp(medicine);
  return v > 0 ? roundMoney(v) : 0;
}

export function formatRatesHint(source, tier = 'A', batch = null) {
  const effectiveBatch = batch || source?.batch || null;
  const src = effectiveBatch
    ? pricingSource(source?.medicine || source, effectiveBatch)
    : (source || {});
  const stripR = stripSaleRate(src, tier);
  const tabR = tabSaleRate(src, tier, stripR);
  if (!stripR) return 'Set MRP or Rate A';
  if (supportsStripSale(src)) {
    return `Tab ₹${tabR.toFixed(2)} · Strip ₹${stripR.toFixed(2)}`;
  }
  return `₹${tabR.toFixed(2)} each`;
}

export function formatBatchExpiry(batch) {
  if (!batch?.expiry_date) return '';
  const d = new Date(`${batch.expiry_date}T12:00:00`);
  if (Number.isNaN(d.getTime())) return '';
  return `exp ${String(d.getMonth() + 1).padStart(2, '0')}/${d.getFullYear()}`;
}

/** Two-line batch summary for compact table cells — title + meta detail row. */
export function formatBatchSummary(batch) {
  if (!batch) return { title: '', meta: '' };
  const title = batch.batch_number || '—';
  const metaParts = [];
  const expiry = formatBatchExpiry(batch);
  if (expiry) metaParts.push(expiry);
  metaParts.push(`qty ${batch.quantity_in_stock ?? 0}`);
  const rateA = parseFloat(batch.rate_a) || parseFloat(batch.mrp) || 0;
  if (rateA > 0) metaParts.push(`A ₹${formatMoney(rateA)}`);
  const scf = parseInt(batch.strip_conversion_factor, 10) || 0;
  if (scf > 1) metaParts.push(`${scf}/strip`);
  return { title, meta: metaParts.join(' · ') };
}

export function formatBatchLabel(batch) {
  if (!batch) return '';
  const { title, meta } = formatBatchSummary(batch);
  return meta ? `${title} · ${meta}` : title;
}
