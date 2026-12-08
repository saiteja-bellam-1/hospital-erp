import React, { useEffect, useRef, useState } from 'react';
import axios from 'axios';
import { Dialog, DialogContent, DialogHeader, DialogTitle } from '../ui/dialog';
import { Button } from '../ui/button';
import { Badge } from '../ui/badge';
import { Input } from '../ui/input';
import { Label } from '../ui/label';
import {
  Select, SelectContent, SelectItem, SelectTrigger, SelectValue,
} from '../ui/select';
import { Tabs, TabsContent, TabsList, TabsTrigger } from '../ui/tabs';
import { useToast } from '../../hooks/use-toast';
import { downloadPharmacyBlob, followImportJob, ImportJobProgress } from './PharmacyImportDialog';
import {
  Upload, FileSpreadsheet, Loader2, CheckCircle2,
  AlertTriangle, RefreshCw, X, ArrowRight, Save, Trash2, Plus,
} from 'lucide-react';
import QuickMedicineDialog from './QuickMedicineDialog';

const PREVIEW_LIMIT = 500;
const READY_STATUSES = new Set(['new', 'update', 'merged']);

const STATUS_STYLES = {
  new: 'bg-emerald-50 text-emerald-700 border-emerald-200',
  update: 'bg-blue-50 text-blue-700 border-blue-200',
  skip: 'bg-slate-100 text-slate-500 border-slate-200',
  error: 'bg-red-50 text-red-700 border-red-200',
  merged: 'bg-violet-50 text-violet-700 border-violet-200',
};

const STATUS_LABEL = {
  new: 'New',
  update: 'Update',
  skip: 'Skipped',
  error: 'Error',
  merged: 'Merged',
};

// Opening-stock import: how each row's medicine code + name lined up with the catalog.
const MATCH_META = {
  matched: { label: 'Code & name match', cls: 'bg-emerald-50 text-emerald-700 border-emerald-200' },
  name_similar: { label: 'Name similar', cls: 'bg-amber-50 text-amber-700 border-amber-200' },
  name_differs: { label: 'Name mismatch', cls: 'bg-red-50 text-red-700 border-red-200' },
  code_only: { label: 'Code only', cls: 'bg-slate-100 text-slate-600 border-slate-200' },
  name_only: { label: 'Matched by name', cls: 'bg-blue-50 text-blue-700 border-blue-200' },
  code_not_found_name_matched: { label: 'Code unknown · name matched', cls: 'bg-amber-50 text-amber-700 border-amber-200' },
  not_found: { label: 'Not in catalog', cls: 'bg-red-50 text-red-700 border-red-200' },
  created: { label: 'New medicine', cls: 'bg-violet-50 text-violet-700 border-violet-200' },
  ambiguous: { label: 'Ambiguous name', cls: 'bg-red-50 text-red-700 border-red-200' },
};

const STEPS = [
  { id: 'details', label: '1. File' },
  { id: 'rows', label: '2. Rows' },
  { id: 'mapping', label: '3. Mapping' },
  { id: 'import', label: '4. Import' },
];

export const MEDICINE_MAP_FIELDS = [
  { key: 'medicine_code', label: 'Medicine code', required: true },
  { key: 'name', label: 'Name', required: true },
  { key: 'category', label: 'Category', required: true },
  { key: 'generic_name', label: 'Generic name', required: false },
  { key: 'mrp', label: 'MRP', required: false },
  { key: 'purchase_rate', label: 'Purchase rate (PTR)', required: false },
  { key: 'rate_a', label: 'Rate A (sale)', required: false },
  { key: 'rate_b', label: 'Rate B (sale)', required: false },
  { key: 'packaging', label: 'Pack / packaging', required: false },
  { key: 'strip_conversion_factor', label: 'Tabs / strip', required: false },
  { key: 'manufacturer', label: 'Manufacturer', required: false },
  { key: 'company', label: 'Company', required: false },
  { key: 'hsn_code', label: 'HSN code', required: false },
  { key: 'sgst_pct', label: 'SGST %', required: false },
  { key: 'cgst_pct', label: 'CGST %', required: false },
  { key: 'salt', label: 'Salt', required: false },
  { key: 'uom', label: 'UoM', required: false },
  { key: 'rack_code', label: 'Rack', required: false },
  { key: 'barcode', label: 'Barcode', required: false },
  { key: 'dosage_form', label: 'Dosage form', required: false },
  { key: 'strength', label: 'Strength', required: false },
  { key: 'unit_price', label: 'Unit price', required: false },
];

export const OPENING_STOCK_MAP_FIELDS = [
  { key: 'medicine_code', label: 'Medicine code', required: false },
  { key: 'medicine_name', label: 'Medicine name', required: false },
  { key: 'batch_number', label: 'Batch number', required: true },
  { key: 'expiry_date', label: 'Expiry date', required: true },
  { key: 'quantity', label: 'Quantity', required: true },
  { key: 'qty_unit', label: 'Qty unit (tablet / strip)', required: false },
  { key: 'manufacturer', label: 'Manufacturer', required: false },
  { key: 'strip_conversion_factor', label: 'Strip conversion (tabs / strip)', required: false },
  { key: 'packaging', label: 'Pack / packaging', required: false },
  { key: 'mrp', label: 'MRP', required: false },
  { key: 'purchase_rate', label: 'Purchase rate (PTR)', required: false },
  { key: 'rate_a', label: 'Rate A (sale)', required: false },
  { key: 'rate_b', label: 'Rate B (sale)', required: false },
  { key: 'cost_price', label: 'Cost price (per tab)', required: false },
  { key: 'selling_price', label: 'Selling price', required: false },
  { key: 'store_code', label: 'Store code', required: false },
  { key: 'supplier_name', label: 'Supplier name', required: false },
  { key: 'hsn_code', label: 'HSN code', required: false },
  { key: 'free_quantity', label: 'Free quantity', required: false },
  { key: 'discount_pct', label: 'Discount %', required: false },
  { key: 'gst_pct', label: 'GST % (for new medicines)', required: false },
  { key: 'category', label: 'Category (for new medicines)', required: false },
  { key: 'notes', label: 'Notes', required: false },
];

export const SALE_MAP_FIELDS = [
  { key: 'sale_date', label: 'Sale date', required: true },
  { key: 'quantity', label: 'Quantity', required: true },
  { key: 'medicine_name', label: 'Medicine name', required: false },
  { key: 'medicine_code', label: 'Medicine code', required: false },
  { key: 'sale_number', label: 'Sale / bill number', required: false },
  { key: 'batch_number', label: 'Batch number', required: false },
  { key: 'rate', label: 'Rate', required: false },
  { key: 'discount_pct', label: 'Discount %', required: false },
  { key: 'qty_unit', label: 'Qty unit (tablet / strip)', required: false },
  { key: 'rate_tier', label: 'Rate tier (A / B)', required: false },
  { key: 'payment_type', label: 'Payment (cash / credit)', required: false },
  { key: 'tax_mode', label: 'Tax mode', required: false },
  { key: 'store_code', label: 'Store code', required: false },
  { key: 'patient_name', label: 'Patient name', required: false },
  { key: 'patient_phone', label: 'Patient phone', required: false },
  { key: 'patient_address', label: 'Patient address', required: false },
  { key: 'doctor_name', label: 'Doctor name', required: false },
  { key: 'doctor_number', label: 'Doctor number', required: false },
  { key: 'bill_discount_amount', label: 'Bill discount', required: false },
];

function toColLetter(raw) {
  return String(raw || '').toUpperCase().replace(/[^A-Z]/g, '').slice(0, 3);
}

function excelLetterFromIndex(idx) {
  let n = idx + 1;
  let s = '';
  while (n > 0) {
    const rem = (n - 1) % 26;
    s = String.fromCharCode(65 + rem) + s;
    n = Math.floor((n - 1) / 26);
  }
  return s;
}

function normalizeLoadedMapping(raw, fieldKeys) {
  if (!raw || typeof raw !== 'object') return {};
  const keys = Object.keys(raw);
  const next = {};
  if (keys.some((k) => fieldKeys.has(k))) {
    keys.forEach((k) => {
      const letter = toColLetter(raw[k]);
      if (fieldKeys.has(k) && letter) next[k] = letter;
    });
    return next;
  }
  keys.forEach((h) => {
    const field = raw[h];
    if (!field || field === 'ignore' || !fieldKeys.has(field)) return;
    const m = String(h).match(/^cl(\d+)$/i);
    if (m) next[field] = excelLetterFromIndex(parseInt(m[1], 10) - 1);
    else {
      const letter = toColLetter(h);
      if (letter) next[field] = letter;
    }
  });
  return next;
}

const compactHeader = (h) => String(h || '').toLowerCase().replace(/[^a-z0-9%]+/g, '');

// {field: 'C'} → {field: {header: 'Med Name', column: 'C'}} so the server (and
// saved mappings) follow the column by its heading even if columns move.
function mappingForServer(mapping, columns) {
  const headerByLetter = {};
  (columns || []).forEach((c) => { headerByLetter[c.letter] = c.header || ''; });
  const out = {};
  Object.entries(mapping || {}).forEach(([field, v]) => {
    const col = toColLetter(v);
    if (!col) return;
    const header = headerByLetter[col];
    out[field] = header ? { header, column: col } : col;
  });
  return out;
}

// Saved mapping (headings, letters or legacy shapes) → {field: letter} for this
// file. Headings not present in this file are returned in `missing`.
function resolveLoadedMapping(raw, fieldKeys, columns) {
  const missing = {};
  if (!raw || typeof raw !== 'object') return { mapping: {}, missing };
  const keys = Object.keys(raw);
  if (!keys.some((k) => fieldKeys.has(k))) {
    return { mapping: normalizeLoadedMapping(raw, fieldKeys), missing };
  }
  const byHeader = {};
  const headerAt = {};
  const letters = new Set();
  (columns || []).forEach((c) => {
    letters.add(c.letter);
    if (!c.header) return;
    const k = compactHeader(c.header);
    if (!(k in byHeader)) byHeader[k] = c.letter;
    headerAt[c.letter] = k;
  });
  const hasHeaders = Object.keys(byHeader).length > 0;
  const mapping = {};
  keys.forEach((field) => {
    if (!fieldKeys.has(field)) return;
    const v = raw[field];
    if (v && typeof v === 'object') {
      const hk = compactHeader(v.header);
      const col = toColLetter(v.column || v.letter);
      if (col && hk && headerAt[col] === hk) mapping[field] = col;
      else if (hk && byHeader[hk]) mapping[field] = byHeader[hk];
      else if (col && (!hk || !hasHeaders)) mapping[field] = col;
      else if (v.header) missing[field] = v.header;
      return;
    }
    const text = String(v || '').trim();
    if (!text) return;
    const hk = compactHeader(text);
    if (byHeader[hk]) mapping[field] = byHeader[hk];
    else if (/^[A-Za-z]{1,3}$/.test(text) && (letters.has(text.toUpperCase()) || !letters.size)) {
      mapping[field] = text.toUpperCase();
    } else missing[field] = text;
  });
  return { mapping, missing };
}

function unmatchedName(item) {
  if (!item) return '';
  return typeof item === 'string' ? item : String(item.name || '');
}

function normalizeUnmatched(list) {
  return (list || []).map((item) => (typeof item === 'string' ? { name: item } : item));
}

function prefillFromUnmatched(item) {
  const raw = typeof item === 'string' ? { name: item } : (item || {});
  const vendor = String(raw.medicine_code || '').trim();
  return {
    name: raw.name || '',
    medicine_code: vendor.length > 0 && vendor.length <= 20 ? vendor : '',
    pack_size: raw.pack_size || '',
    manufacturer: raw.manufacturer || '',
    mrp: raw.mrp,
    purchase_rate: raw.purchase_rate,
    rate_a: raw.mrp,
    rate_b: raw.mrp,
    strip_conversion_factor: raw.strip_conversion_factor || 1,
  };
}

export default function MappedImportDialog({
  open,
  onOpenChange,
  onImported,
  title,
  entityLabel,
  inspectUrl,
  importUrl,
  templateUrl,
  mappingsUrl,
  mapFields,
  detailsHelp,
  mappingHelp,
  importHelp,
  fileHint,
  showDuplicateSelect = true,
  showAffectStock = false,
  defaultAffectStock = false,
  showUnmatchedMedicines = false,
  requireAny = null,
  commitLabel = 'Import',
  jobStatusBase = '',
  showNameMismatchSelect = false,
  // Opening stock: let the operator import the rows that matched and leave
  // out unmatched / error rows. Purchases keep blocking (an invoice must be whole).
  allowPartialImport = false,
  // Opening stock: offer to create medicines that are not in the catalog.
  showCreateMissingToggle = false,
}) {
  const { toast } = useToast();
  const fileInputRef = useRef(null);
  const fieldKeys = new Set((mapFields || []).map((f) => f.key));
  const requiredFields = (mapFields || []).filter((f) => f.required);

  const [step, setStep] = useState('details');
  const [file, setFile] = useState(null);
  const [rowStart, setRowStart] = useState('');
  const [rowEnd, setRowEnd] = useState('');
  const [headingRow, setHeadingRow] = useState('');
  const [presetMissing, setPresetMissing] = useState({});
  const [onDuplicate, setOnDuplicate] = useState('skip');
  const [affectStock, setAffectStock] = useState(defaultAffectStock);
  const [onNameMismatch, setOnNameMismatch] = useState('skip');
  const [createMissing, setCreateMissing] = useState(false);
  const [previewFilter, setPreviewFilter] = useState('all');

  const [inspecting, setInspecting] = useState(false);
  const [analyzing, setAnalyzing] = useState(false);
  const [importing, setImporting] = useState(false);
  const [savingMapping, setSavingMapping] = useState(false);
  const [inspect, setInspect] = useState(null);
  const [mapping, setMapping] = useState({});
  const [savedMappings, setSavedMappings] = useState([]);
  const [selectedPresetId, setSelectedPresetId] = useState('');
  const [summary, setSummary] = useState(null);
  const [done, setDone] = useState(null);
  const [jobProgress, setJobProgress] = useState(null);
  const runIdRef = useRef(0);
  const openRef = useRef(open);
  openRef.current = open;
  const [mappingName, setMappingName] = useState('');
  const [mappingSaved, setMappingSaved] = useState(false);
  const [medicineDialogOpen, setMedicineDialogOpen] = useState(false);
  const [medicinePrefill, setMedicinePrefill] = useState({});
  const unmatchedQueueRef = useRef([]);

  const reset = () => {
    runIdRef.current += 1;
    setAnalyzing(false);
    setImporting(false);
    setJobProgress(null);
    setStep('details');
    setFile(null);
    setRowStart('');
    setRowEnd('');
    setHeadingRow('');
    setPresetMissing({});
    setOnDuplicate('skip');
    setOnNameMismatch('skip');
    setPreviewFilter('all');
    setCreateMissing(false);
    setAffectStock(defaultAffectStock);
    setInspect(null);
    setMapping({});
    setSelectedPresetId('');
    setSummary(null);
    setDone(null);
    setMappingName('');
    setMappingSaved(false);
    setMedicineDialogOpen(false);
    setMedicinePrefill({});
    unmatchedQueueRef.current = [];
    if (fileInputRef.current) fileInputRef.current.value = '';
  };

  const backgroundRunning = jobProgress?.background
    && (jobProgress.job_status === 'queued' || jobProgress.job_status === 'running');

  const handleClose = (v) => {
    if (medicineDialogOpen) return;
    if ((importing || analyzing) && !backgroundRunning) return;
    if (inspecting || savingMapping) return;
    if (!v && !backgroundRunning) reset();
    onOpenChange(v);
  };

  const feedback = (msg, type) => {
    if (type === 'error') toast({ variant: 'destructive', title: msg });
    else toast({ title: msg });
  };

  const loadSavedMappings = async () => {
    try {
      const r = await axios.get(mappingsUrl);
      setSavedMappings(r.data || []);
    } catch {
      setSavedMappings([]);
    }
  };

  useEffect(() => {
    if (!open) return;
    loadSavedMappings();
  }, [open, mappingsUrl]);

  useEffect(() => () => { runIdRef.current += 1; }, []);

  const inspectFile = async (f, {
    rowStart: rs, rowEnd: re, headingRow: hr, preserveRows = false, preserveMapping = false,
  } = {}) => {
    setInspecting(true);
    setSummary(null);
    setDone(null);
    setMappingSaved(false);
    try {
      const fd = new FormData();
      fd.append('file', f);
      const startVal = rs !== undefined && rs !== null && rs !== '' ? Number(rs) : 1;
      fd.append('row_start', String(startVal));
      if (re !== undefined && re !== null && re !== '') {
        fd.append('row_end', String(Number(re)));
      }
      if (hr !== undefined && hr !== null && hr !== '') {
        fd.append('header_row', String(Number(hr)));
      }
      const res = await axios.post(inspectUrl, fd, {
        headers: { 'Content-Type': 'multipart/form-data' },
        timeout: 120000,
      });
      setInspect(res.data);
      setHeadingRow(res.data.heading_row ? String(res.data.heading_row) : '');
      if (!preserveRows) {
        const nextStart = res.data.header_detected && res.data.suggested_row_start
          ? res.data.suggested_row_start
          : (res.data.min_row || startVal || 1);
        setRowStart(String(nextStart));
      }
      if (!preserveMapping) {
        setMapping(res.data.suggested_letter_mapping || {});
        setPresetMissing({});
      }
      return res.data;
    } catch (err) {
      const detail = err.response?.data?.detail;
      feedback(typeof detail === 'string' ? detail : 'Could not read file columns', 'error');
      if (!preserveRows) {
        setInspect(null);
        setMapping({});
        setFile(null);
        if (fileInputRef.current) fileInputRef.current.value = '';
      }
      throw err;
    } finally {
      setInspecting(false);
    }
  };

  const onFileChange = (e) => {
    runIdRef.current += 1;
    setAnalyzing(false);
    setImporting(false);
    setJobProgress(null);
    const f = e.target.files?.[0] || null;
    setFile(f);
    if (f) {
      setRowStart('1');
      setRowEnd('');
      setMapping({});
      inspectFile(f, { rowStart: 1, rowEnd: '' });
    } else {
      setInspect(null);
      setMapping({});
      setSummary(null);
      setDone(null);
      setRowStart('');
      setRowEnd('');
    }
  };

  const setFieldLetter = (field, raw) => {
    const letter = toColLetter(raw);
    setMapping((prev) => {
      const next = { ...prev };
      if (letter) next[field] = letter;
      else delete next[field];
      return next;
    });
    setPresetMissing((prev) => {
      if (!(field in prev)) return prev;
      const next = { ...prev };
      delete next[field];
      return next;
    });
    setSummary(null);
    setDone(null);
    setMappingSaved(false);
  };

  const anyGroupReady = !requireAny || requireAny.every((group) => (
    group.some((k) => toColLetter(mapping[k]))
  ));
  const mappingReady = requiredFields.every((f) => toColLetter(mapping[f.key])) && anyGroupReady;

  const applyPreset = (id) => {
    setSelectedPresetId(id);
    const preset = savedMappings.find((m) => String(m.id) === String(id));
    if (!preset) return;
    const { mapping: loaded, missing } = resolveLoadedMapping(
      preset.column_mapping || {}, fieldKeys, inspect?.columns,
    );
    setMapping(loaded);
    setPresetMissing(missing);
    // Rows are taken from the file itself (heading detection) unless the saved
    // mapping was letter-only, where its row range is the only clue we have.
    const byHeading = Object.values(preset.column_mapping || {}).some((v) => v && typeof v === 'object');
    if (!byHeading && preset.default_row_start != null) setRowStart(String(preset.default_row_start));
    if (!byHeading && preset.default_row_end != null) setRowEnd(String(preset.default_row_end));
    setMappingName(preset.name || '');
    setSummary(null);
    setDone(null);
    setMappingSaved(false);
    const nMissing = Object.keys(missing).length;
    feedback(
      nMissing
        ? `Loaded “${preset.name}” — ${nMissing} column(s) not found in this file, pick them below`
        : `Loaded mapping “${preset.name}”`,
      nMissing ? 'error' : undefined,
    );
  };

  const deletePreset = async (id) => {
    try {
      await axios.delete(`${mappingsUrl}/${id}`);
      setSavedMappings((prev) => prev.filter((m) => m.id !== id));
      if (String(selectedPresetId) === String(id)) setSelectedPresetId('');
      feedback('Saved mapping deleted');
    } catch (err) {
      const detail = err.response?.data?.detail;
      feedback(typeof detail === 'string' ? detail : 'Failed to delete mapping', 'error');
    }
  };

  const appendImportFields = (fd, overrides = {}) => {
    fd.append('file', file);
    fd.append('on_duplicate', onDuplicate);
    fd.append('column_mapping', JSON.stringify(mappingForServer(mapping, inspect?.columns)));
    fd.append('header_row', headingRow !== '' && headingRow != null ? String(Number(headingRow)) : '0');
    if (rowStart !== '' && rowStart != null) fd.append('row_start', String(Number(rowStart)));
    if (rowEnd !== '' && rowEnd != null) fd.append('row_end', String(Number(rowEnd)));
    if (showAffectStock) fd.append('affect_stock', affectStock ? 'true' : 'false');
    if (showNameMismatchSelect) fd.append('on_name_mismatch', onNameMismatch);
    if (showCreateMissingToggle) {
      const cm = overrides.createMissing ?? createMissing;
      fd.append('create_missing_medicines', cm ? 'true' : 'false');
    }
  };

  const runImport = async (dryRun, overrides = {}) => {
    if (!file) return null;
    const runId = ++runIdRef.current;
    const setBusy = dryRun ? setAnalyzing : setImporting;
    setBusy(true);
    try {
      const fd = new FormData();
      appendImportFields(fd, overrides);
      fd.append('dry_run', dryRun ? 'true' : 'false');
      const res = await axios.post(importUrl, fd, {
        headers: { 'Content-Type': 'multipart/form-data' },
        timeout: 120000,
      });
      let data = res.data;
      if (jobStatusBase && data?.background && (data.job_status === 'queued' || data.job_status === 'running')) {
        setJobProgress(data);
        data = await followImportJob(
          data,
          jobStatusBase,
          (snap) => { if (runId === runIdRef.current) setJobProgress(snap); },
          () => runId !== runIdRef.current,
        );
      }
      if (runId !== runIdRef.current) return data;
      setJobProgress(null);
      if (dryRun) {
        setSummary(data);
        setStep('import');
        return data;
      }
      setDone(data);
      onImported?.();
      if (openRef.current) {
        feedback(
          `Imported: ${data.created} new, ${data.updated} updated, ${data.skipped} skipped`,
        );
      }
      return data;
    } catch (err) {
      if (runId !== runIdRef.current) return null;
      setJobProgress(null);
      if (openRef.current) {
        const detail = err.importMessage || err.response?.data?.detail;
        feedback(typeof detail === 'string' ? detail : 'Import failed', 'error');
      }
      return null;
    } finally {
      if (runId === runIdRef.current) setBusy(false);
    }
  };

  const saveMappingPreset = async () => {
    const name = mappingName.trim();
    if (!name) {
      feedback('Enter a name for this mapping', 'error');
      return;
    }
    if (!mappingReady) {
      feedback('Enter columns for all required fields before saving', 'error');
      return;
    }
    setSavingMapping(true);
    try {
      const payload = {
        name,
        column_mapping: mappingForServer(mapping, inspect?.columns),
        format_hint: inspect?.format_hint || null,
        default_row_start: rowStart !== '' ? Number(rowStart) : null,
        default_row_end: rowEnd !== '' ? Number(rowEnd) : null,
      };
      const res = await axios.post(mappingsUrl, payload);
      setMappingSaved(true);
      await loadSavedMappings();
      setSelectedPresetId(String(res.data.id));
      feedback(`Mapping “${name}” saved`);
    } catch (err) {
      const detail = err.response?.data?.detail;
      feedback(typeof detail === 'string' ? detail : 'Failed to save mapping', 'error');
    } finally {
      setSavingMapping(false);
    }
  };

  const detailsReady = !!file && !!inspect;
  const rowsReady = detailsReady
    && rowStart !== ''
    && Number(rowStart) > 0
    && (rowEnd === '' || Number(rowEnd) >= Number(rowStart));
  const canProceedMapping = rowsReady && mappingReady;

  const result = done || summary;
  const previewRows = result?.preview || [];
  const readyRows = previewRows.filter((r) => READY_STATUSES.has(r.status));
  const problemRows = previewRows.filter((r) => !READY_STATUSES.has(r.status));
  const filteredPreview = previewFilter === 'ready' ? readyRows
    : previewFilter === 'problems' ? problemRows : previewRows;
  const visiblePreview = filteredPreview.slice(0, PREVIEW_LIMIT);
  const hiddenCount = (result?.preview_omitted || 0) + Math.max(0, filteredPreview.length - PREVIEW_LIMIT);
  const unmatched = showUnmatchedMedicines ? normalizeUnmatched(result?.unmatched_medicines) : [];
  const otherErrors = (result?.errors || []).filter((e) => {
    const m = String(e.message || '').toLowerCase();
    return !showUnmatchedMedicines
      || !(m.includes('not found in catalog') || /^medicine '.*' not found/.test(m));
  });
  const hasMatchInfo = previewRows.some((r) => r.match_status);

  // Column picker options: "I · Expiry — e.g. May-31" (letters from the file).
  const sampleByLetter = {};
  (inspect?.sample_preview || []).forEach((c) => { sampleByLetter[c.letter] = c.value; });
  const headerCounts = {};
  (inspect?.columns || []).forEach((c) => {
    if (c.header) headerCounts[compactHeader(c.header)] = (headerCounts[compactHeader(c.header)] || 0) + 1;
  });
  const columnOptions = inspect?.columns
    ? inspect.columns.map((c) => ({
      letter: c.letter,
      header: c.header,
      dupHeader: !!c.header && headerCounts[compactHeader(c.header)] > 1,
      sample: (c.samples || [])[0] ?? '',
      samples: c.samples || [],
    }))
    : (inspect?.header_preview || []).map((c) => ({
      letter: c.letter,
      header: inspect?.header_detected ? c.value : '',
      sample: sampleByLetter[c.letter] ?? (inspect?.header_detected ? '' : c.value),
      samples: [],
    }));
  const optionLetters = new Set(columnOptions.map((o) => o.letter));
  const letterUseCount = {};
  Object.values(mapping || {}).forEach((l) => {
    const k = toColLetter(l);
    if (k) letterUseCount[k] = (letterUseCount[k] || 0) + 1;
  });
  const matchCounts = result?.match_counts || {};

  const openAddMedicine = (item, rest = []) => {
    unmatchedQueueRef.current = rest;
    setMedicinePrefill(prefillFromUnmatched(item));
    setMedicineDialogOpen(true);
  };

  const startAddQueue = (fromItem) => {
    const startIdx = fromItem
      ? unmatched.findIndex((u) => unmatchedName(u) === unmatchedName(fromItem))
      : 0;
    const idx = startIdx < 0 ? 0 : startIdx;
    const item = unmatched[idx];
    if (!item) return;
    openAddMedicine(item, unmatched.slice(idx + 1));
  };

  const handleMedicineCreated = async (created) => {
    const rest = [...unmatchedQueueRef.current];
    unmatchedQueueRef.current = [];
    setMedicineDialogOpen(false);
    const data = await runImport(true);
    const still = normalizeUnmatched(data?.unmatched_medicines);
    if (!still.length) return;
    const createdKey = unmatchedName(created).trim().toLowerCase();
    const remaining = still.filter((u) => unmatchedName(u).trim().toLowerCase() !== createdKey);
    const next = rest.find((q) => remaining.some(
      (s) => unmatchedName(s).toLowerCase() === unmatchedName(q).toLowerCase(),
    )) || remaining[0];
    if (!next) return;
    const nextRest = remaining.filter(
      (s) => unmatchedName(s).toLowerCase() !== unmatchedName(next).toLowerCase(),
    );
    openAddMedicine(next, nextRest);
  };

  const importableCount = summary ? (summary.created || 0) + (summary.updated || 0) + (summary.merged || 0) : 0;
  const leftOutCount = summary ? (summary.skipped || 0) + (summary.error_count || 0) : 0;
  const partialCommit = allowPartialImport && leftOutCount > 0;
  const canCommit = !!summary
    && (allowPartialImport ? importableCount > 0 : unmatched.length === 0)
    && (summary.created + summary.updated + summary.skipped + (summary.error_count || 0) > 0
      || (summary.preview || []).length > 0)
    && !importing
    && !analyzing;

  return (
    <>
    <Dialog open={open} onOpenChange={handleClose}>
      <DialogContent className="max-w-4xl">
        <DialogHeader>
          <DialogTitle className="flex items-center gap-2">
            <Upload className="h-5 w-5 text-indigo-500" /> {title}
          </DialogTitle>
        </DialogHeader>

        <Tabs value={step} onValueChange={setStep} className="w-full">
          <TabsList className="grid w-full grid-cols-4 h-auto">
            {STEPS.map((s) => (
              <TabsTrigger key={s.id} value={s.id} className="text-xs py-2">
                {s.label}
              </TabsTrigger>
            ))}
          </TabsList>

          <div className="max-h-[72vh] overflow-y-auto pr-1 mt-3 space-y-4">
            <TabsContent value="details" className="mt-0 space-y-4">
              <div className="text-xs text-slate-500 bg-slate-50 rounded-lg p-3 leading-relaxed">
                {detailsHelp}
              </div>

              <div className="border-2 border-dashed border-slate-200 rounded-lg p-5 text-center">
                <input
                  ref={fileInputRef}
                  type="file"
                  accept=".xlsx,.csv"
                  onChange={onFileChange}
                  className="hidden"
                />
                {file ? (
                  <div className="flex items-center justify-center gap-2 text-sm">
                    <FileSpreadsheet className="h-4 w-4 text-indigo-500" />
                    <span className="font-medium text-slate-700">{file.name}</span>
                    {inspecting && <Loader2 className="h-4 w-4 animate-spin text-slate-400" />}
                    {inspect && (
                      <Badge variant="outline" className="text-[10px]">
                        {inspect.file_line_count || inspect.row_count || 0} lines
                      </Badge>
                    )}
                    <button type="button" className="text-slate-400 hover:text-red-500" onClick={reset}>
                      <X className="h-4 w-4" />
                    </button>
                  </div>
                ) : (
                  <>
                    <Upload className="h-8 w-8 text-slate-300 mx-auto mb-2" />
                    <p className="text-sm text-slate-500 mb-2">{fileHint || `Choose an .xlsx or .csv ${entityLabel} file`}</p>
                    <Button variant="outline" size="sm" onClick={() => fileInputRef.current?.click()}>
                      Select File
                    </Button>
                  </>
                )}
              </div>

              {showDuplicateSelect && (
                <div className="space-y-1.5">
                  <Label className="text-xs">If a record already exists</Label>
                  <Select value={onDuplicate} onValueChange={setOnDuplicate}>
                    <SelectTrigger className="h-9 text-sm">
                      <SelectValue />
                    </SelectTrigger>
                    <SelectContent>
                      <SelectItem value="skip">Skip existing</SelectItem>
                      <SelectItem value="update">Update existing</SelectItem>
                    </SelectContent>
                  </Select>
                </div>
              )}

              {showAffectStock && (
                <div className="space-y-1.5">
                  <Label className="text-xs">Stock</Label>
                  <Select
                    value={affectStock ? 'deduct' : 'record'}
                    onValueChange={(v) => setAffectStock(v === 'deduct')}
                  >
                    <SelectTrigger className="h-9 text-sm">
                      <SelectValue />
                    </SelectTrigger>
                    <SelectContent>
                      <SelectItem value="record">Record only (do not change stock)</SelectItem>
                      <SelectItem value="deduct">Deduct stock from existing batches</SelectItem>
                    </SelectContent>
                  </Select>
                </div>
              )}

              <div className="flex justify-between items-center pt-2 border-t">
                <Button
                  variant="outline"
                  size="sm"
                  className="text-xs"
                  onClick={() => downloadPharmacyBlob(templateUrl, `${entityLabel}_import_template.xlsx`, toast)}
                >
                  <FileSpreadsheet className="h-3.5 w-3.5 mr-1.5" /> Template
                </Button>
                <Button size="sm" disabled={!detailsReady} onClick={() => setStep('rows')}>
                  Next: Rows <ArrowRight className="h-3.5 w-3.5 ml-1" />
                </Button>
              </div>
            </TabsContent>

            <TabsContent value="rows" className="mt-0 space-y-4">
              <div className="text-xs text-slate-500 bg-slate-50 rounded-lg p-3 leading-relaxed">
                <span className="font-medium text-slate-700">Heading row</span> is the line that holds
                your column names (Med Name, Batch, Expiry …) — they are used to match columns in the next
                step. <span className="font-medium text-slate-700">Start row</span> is the first
                {' '}<span className="font-medium text-slate-700">data</span> line; title / address lines
                above it are ignored. <span className="font-medium text-slate-700">End row</span> is
                optional — leave blank to import through the end of the file.
                {inspect?.file_line_count ? (
                  <span>
                    {' '}This file has{' '}
                    <span className="font-medium text-slate-700">{inspect.file_line_count}</span> lines.
                  </span>
                ) : null}
                {inspect?.heading_row ? (
                  <span className="block mt-1 text-emerald-700">
                    Column names found on line {inspect.heading_row} — start row is set to the line after it.
                  </span>
                ) : inspect ? (
                  <span className="block mt-1 text-amber-700">
                    No heading line found — enter the line with column names, or leave it blank if the file has none.
                  </span>
                ) : null}
              </div>

              <div className="grid grid-cols-3 gap-3">
                <div className="space-y-1.5">
                  <Label className="text-xs">Heading row (column names)</Label>
                  <Input
                    type="number"
                    min={1}
                    className="h-9 text-sm"
                    value={headingRow}
                    placeholder="None"
                    onChange={(e) => setHeadingRow(e.target.value)}
                    onBlur={() => {
                      const cur = inspect?.heading_row ? String(inspect.heading_row) : '';
                      if (!file || String(headingRow) === cur) return;
                      const hr = headingRow === '' ? 0 : Number(headingRow);
                      inspectFile(file, {
                        headingRow: hr,
                        rowStart: hr ? hr + 1 : 1,
                        rowEnd,
                      }).catch(() => {});
                    }}
                    onKeyDown={(e) => { if (e.key === 'Enter') e.currentTarget.blur(); }}
                  />
                </div>
                <div className="space-y-1.5">
                  <Label className="text-xs">Start row (first data line) *</Label>
                  <Input
                    type="number"
                    min={1}
                    className="h-9 text-sm"
                    value={rowStart}
                    onChange={(e) => { setRowStart(e.target.value); setSummary(null); setDone(null); }}
                    placeholder="1"
                  />
                </div>
                <div className="space-y-1.5">
                  <Label className="text-xs">End row (optional)</Label>
                  <Input
                    type="number"
                    min={1}
                    className="h-9 text-sm"
                    value={rowEnd}
                    onChange={(e) => { setRowEnd(e.target.value); setSummary(null); setDone(null); }}
                    placeholder={inspect?.file_line_count ? `Through ${inspect.file_line_count}` : 'Through end of file'}
                  />
                </div>
              </div>

              {columnOptions.length > 0 && (
                <div className="border border-slate-200 rounded-lg overflow-hidden">
                  <div className="px-3 py-1.5 text-[10px] uppercase tracking-wider text-slate-400 bg-slate-50 border-b">
                    Columns in your file ({columnOptions.length})
                  </div>
                  <div className="max-h-48 overflow-y-auto divide-y divide-slate-50">
                    {columnOptions.map((o) => (
                      <div key={o.letter} className="grid grid-cols-[2.5rem_1fr_1fr] gap-2 px-3 py-1 text-xs">
                        <span className="font-mono text-slate-400">{o.letter}</span>
                        <span className={o.header ? 'text-slate-800 font-medium truncate' : 'text-slate-400 italic'}>
                          {o.header || 'no name'}
                        </span>
                        <span className="text-slate-500 truncate">{(o.samples.length ? o.samples : [o.sample]).filter(Boolean).join(' · ')}</span>
                      </div>
                    ))}
                  </div>
                </div>
              )}

              <div className="flex justify-between pt-2 border-t">
                <Button variant="outline" size="sm" onClick={() => setStep('details')}>Back</Button>
                <Button size="sm" disabled={!rowsReady || inspecting} onClick={() => setStep('mapping')}>
                  Next: Mapping <ArrowRight className="h-3.5 w-3.5 ml-1" />
                </Button>
              </div>
            </TabsContent>

            <TabsContent value="mapping" className="mt-0 space-y-4">
              <div className="flex flex-wrap items-end gap-2">
                <div className="flex-1 min-w-[200px] space-y-1.5">
                  <Label className="text-xs">Load saved mapping</Label>
                  <Select
                    value={selectedPresetId || undefined}
                    onValueChange={applyPreset}
                  >
                    <SelectTrigger className="h-9 text-sm">
                      <SelectValue placeholder="Choose a saved mapping…" />
                    </SelectTrigger>
                    <SelectContent>
                      {savedMappings.length === 0 ? (
                        <div className="px-2 py-1.5 text-xs text-slate-400">No saved mappings yet</div>
                      ) : savedMappings.map((m) => (
                        <SelectItem key={m.id} value={String(m.id)} className="text-sm">
                          {m.name}
                        </SelectItem>
                      ))}
                    </SelectContent>
                  </Select>
                </div>
                {selectedPresetId && (
                  <Button
                    variant="outline"
                    size="sm"
                    className="text-xs text-red-600"
                    onClick={() => deletePreset(selectedPresetId)}
                  >
                    <Trash2 className="h-3.5 w-3.5 mr-1" /> Delete
                  </Button>
                )}
                <Button
                  variant="ghost"
                  size="sm"
                  className="text-xs"
                  onClick={() => {
                    setMapping({});
                    setSelectedPresetId('');
                    setSummary(null);
                    setDone(null);
                  }}
                >
                  Clear columns
                </Button>
              </div>

              <div className="text-xs text-slate-500 bg-slate-50 rounded-lg p-3 leading-relaxed">
                {mappingHelp || (
                  <>
                    Pick the column from your file for each field — columns are listed by their
                    names from the heading row, with sample values. Fields marked * must be mapped.
                    Saved mappings remember column <span className="font-medium">names</span>, so they still
                    work when a file has extra or re-ordered columns.
                    {requireAny ? ' Map at least one of medicine name or medicine code.' : null}
                  </>
                )}
              </div>

              {Object.keys(presetMissing).length > 0 && (
                <div className="text-xs text-amber-800 bg-amber-50 border border-amber-200 rounded-md px-3 py-2">
                  These saved columns are not in this file — pick them again:{' '}
                  {Object.entries(presetMissing).map(([k, h]) => (
                    <span key={k} className="mr-2">
                      <span className="font-medium">{mapFields.find((f) => f.key === k)?.label || k}</span>
                      {' '}(was “{h}”)
                    </span>
                  ))}
                </div>
              )}

              <div className="border border-slate-200 rounded-lg overflow-hidden">
                <div className={`grid ${columnOptions.length ? 'grid-cols-[1fr_18rem]' : 'grid-cols-[1fr_6rem]'} gap-2 px-3 py-2 text-[10px] uppercase tracking-wider text-slate-400 border-b bg-slate-50`}>
                  <div>Field</div>
                  <div>Column in your file</div>
                </div>
                <div className="divide-y divide-slate-50 max-h-80 overflow-y-auto">
                  {mapFields.map((f) => (
                    <div key={f.key} className={`grid ${columnOptions.length ? 'grid-cols-[1fr_18rem]' : 'grid-cols-[1fr_6rem]'} gap-2 items-center px-3 py-2`}>
                      <Label className={`text-sm ${f.required ? 'text-slate-800' : 'text-slate-600'}`}>
                        {f.label}
                        {f.required && <span className="text-red-500 ml-0.5">*</span>}
                      </Label>
                      {columnOptions.length ? (() => {
                        const cur = toColLetter(mapping[f.key]) || '';
                        const opt = columnOptions.find((o) => o.letter === cur);
                        return (
                          <div>
                            <Select
                              value={cur || '__none__'}
                              onValueChange={(v) => setFieldLetter(f.key, v === '__none__' ? '' : v)}
                            >
                              <SelectTrigger className={`h-8 text-xs ${cur && letterUseCount[cur] > 1 ? 'border-amber-400' : ''} ${presetMissing[f.key] ? 'border-amber-400' : ''}`}>
                                <SelectValue placeholder="— Not mapped —" />
                              </SelectTrigger>
                              <SelectContent className="max-h-72">
                                <SelectItem value="__none__">— Not mapped —</SelectItem>
                                {cur && !optionLetters.has(cur) && (
                                  <SelectItem value={cur}>{cur}</SelectItem>
                                )}
                                {columnOptions.map((o) => (
                                  <SelectItem key={o.letter} value={o.letter}>
                                    {o.header
                                      ? <span className="font-medium">{o.header}</span>
                                      : <span className="italic text-slate-400">Column {o.letter}</span>}
                                    <span className="text-slate-400">
                                      {o.header && o.dupHeader ? ` (col ${o.letter})` : ''}
                                      {o.sample !== '' && o.sample != null ? ` — e.g. ${String(o.sample).slice(0, 24)}` : ''}
                                    </span>
                                  </SelectItem>
                                ))}
                              </SelectContent>
                            </Select>
                            {cur && opt && (
                              <div className="text-[10px] text-slate-400 mt-0.5 truncate">
                                <span className="font-mono">col {opt.letter}</span> · e.g.{' '}
                                <span className="text-slate-600">{(opt.samples?.length ? opt.samples : [opt.sample]).filter(Boolean).join(', ') || '(blank)'}</span>
                                {letterUseCount[cur] > 1 && (
                                  <span className="text-amber-600"> · column used for more than one field</span>
                                )}
                              </div>
                            )}
                          </div>
                        );
                      })() : (
                        <Input
                          className="h-8 text-sm font-mono uppercase text-center"
                          value={mapping[f.key] || ''}
                          onChange={(e) => setFieldLetter(f.key, e.target.value)}
                          placeholder={f.required ? 'A' : ''}
                          maxLength={3}
                        />
                      )}
                    </div>
                  ))}
                </div>
              </div>

              <div className="border border-slate-200 rounded-lg p-3 space-y-2">
                <div className="text-xs font-medium text-slate-700">Save this mapping</div>
                <div className="text-[11px] text-slate-500">
                  Name and save the current column map (and row range) to reuse on similar files.
                </div>
                <div className="flex flex-wrap items-end gap-2">
                  <div className="flex-1 min-w-[180px] space-y-1">
                    <Label className="text-xs">Mapping name</Label>
                    <Input
                      className="h-9 text-sm"
                      value={mappingName}
                      onChange={(e) => { setMappingName(e.target.value); setMappingSaved(false); }}
                      placeholder="e.g. Vendor catalog CSV"
                    />
                  </div>
                  <Button
                    size="sm"
                    variant="outline"
                    onClick={saveMappingPreset}
                    disabled={savingMapping || !mappingReady || !mappingName.trim()}
                  >
                    {savingMapping
                      ? <Loader2 className="h-4 w-4 mr-2 animate-spin" />
                      : <Save className="h-4 w-4 mr-2" />}
                    {mappingSaved ? 'Saved' : 'Save mapping'}
                  </Button>
                </div>
              </div>

              <div className="flex justify-between pt-2 border-t">
                <Button variant="outline" size="sm" onClick={() => setStep('rows')}>Back</Button>
                <Button size="sm" disabled={!canProceedMapping} onClick={() => setStep('import')}>
                  Next: Import <ArrowRight className="h-3.5 w-3.5 ml-1" />
                </Button>
              </div>
            </TabsContent>

            <TabsContent value="import" className="mt-0 space-y-4">
              <div className="rounded-lg border border-slate-200 p-3 text-xs text-slate-600 grid grid-cols-2 gap-x-4 gap-y-1">
                <div><span className="text-slate-400">Rows:</span> {rowStart}{rowEnd ? `–${rowEnd}` : ' → end'}</div>
                <div><span className="text-slate-400">File:</span> {file?.name || '—'}</div>
                {showAffectStock && (
                  <div className="col-span-2">
                    <span className="text-slate-400">Stock:</span>{' '}
                    {affectStock ? 'Deduct from batches' : 'Record only'}
                  </div>
                )}
              </div>

              {!done && (
                <div className="flex flex-wrap items-center justify-between gap-3">
                  <div className="text-xs text-slate-500">
                    {importHelp || 'Preview the rows, then confirm the import.'}
                  </div>
                  <Button
                    size="sm"
                    variant="outline"
                    onClick={() => runImport(true)}
                    disabled={analyzing || !mappingReady}
                  >
                    {analyzing
                      ? <Loader2 className="h-4 w-4 mr-2 animate-spin" />
                      : <RefreshCw className="h-4 w-4 mr-2" />}
                    Preview
                  </Button>
                </div>
              )}

              <ImportJobProgress data={jobProgress} />

              {showNameMismatchSelect && !done && (
                <div className="flex flex-wrap items-center gap-2 text-xs">
                  <Label className="text-xs text-slate-600">If the code exists but the name belongs to another medicine:</Label>
                  <Select
                    value={onNameMismatch}
                    onValueChange={(v) => { setOnNameMismatch(v); setSummary(null); }}
                  >
                    <SelectTrigger className="h-8 w-[220px] text-xs">
                      <SelectValue />
                    </SelectTrigger>
                    <SelectContent>
                      <SelectItem value="skip">Skip the row (safer)</SelectItem>
                      <SelectItem value="use_code">Import using the code</SelectItem>
                    </SelectContent>
                  </Select>
                  {!summary && <span className="text-amber-600">Click Preview to re-check</span>}
                </div>
              )}

              {showCreateMissingToggle && !done && summary && !createMissing && unmatched.length > 0 && (
                <div className="rounded-lg border border-amber-300 bg-amber-50 px-3 py-2.5 text-xs text-amber-900 flex flex-wrap items-center justify-between gap-2">
                  <div>
                    <div className="font-semibold">
                      {(result?.match_counts?.not_found || 0)} row{(result?.match_counts?.not_found || 0) !== 1 ? 's' : ''} have
                      no data problems but their medicines ({unmatched.length}) are not in your catalog yet.
                    </div>
                    <div className="text-amber-800/80">
                      They can&apos;t be imported until the medicines exist. Create them automatically from this file,
                      or add them one by one below.
                    </div>
                  </div>
                  <Button
                    size="sm"
                    className="h-7 text-xs"
                    disabled={analyzing}
                    onClick={() => { setCreateMissing(true); runImport(true, { createMissing: true }); }}
                  >
                    {analyzing && <Loader2 className="h-3.5 w-3.5 mr-1 animate-spin" />}
                    Create {unmatched.length} medicines &amp; re-check
                  </Button>
                </div>
              )}

              {showCreateMissingToggle && !done && (
                <label className="flex items-start gap-2 text-xs text-slate-700 rounded-lg border border-violet-200 bg-violet-50/50 px-3 py-2 cursor-pointer">
                  <input
                    type="checkbox"
                    className="mt-0.5"
                    checked={createMissing}
                    onChange={(e) => {
                      const v = e.target.checked;
                      setCreateMissing(v);
                      if (summary) runImport(true, { createMissing: v });
                    }}
                  />
                  <span>
                    <span className="font-medium">Create medicines that are not in the catalog</span>
                    <span className="block text-[11px] text-slate-500">
                      Uses the name, prices, strip conversion and manufacturer from the file; category “General”,
                      code auto-assigned. Tax comes from an HSN in your master with the same GST %. Review the
                      “New medicine” rows before importing.
                    </span>
                  </span>
                </label>
              )}

              {hasMatchInfo && Object.keys(matchCounts).length > 0 && (
                <div className="flex flex-wrap gap-1.5">
                  {Object.entries(matchCounts).map(([k, n]) => (
                    <span key={k} className={`text-[11px] px-2 py-0.5 rounded border ${MATCH_META[k]?.cls || 'bg-slate-50 border-slate-200'}`}>
                      {MATCH_META[k]?.label || k}: <strong>{n}</strong>
                    </span>
                  ))}
                </div>
              )}

              {result && (
                <div className="grid grid-cols-2 md:grid-cols-4 gap-2">
                  <SummaryStat label="New" value={result.created} color="text-emerald-600" />
                  <SummaryStat label="Updated" value={result.updated} color="text-blue-600" />
                  <SummaryStat label="Skipped" value={result.skipped} color="text-slate-500" />
                  <SummaryStat label="Errors" value={result.error_count} color="text-red-600" />
                </div>
              )}

              {unmatched.length > 0 && (
                <div className="border border-amber-200 bg-amber-50/60 rounded-lg p-3 space-y-2">
                  <div className="flex items-center justify-between gap-2">
                    <div className="flex items-center gap-2 text-xs font-semibold text-amber-800">
                      <AlertTriangle className="h-3.5 w-3.5" />
                      {unmatched.length} medicine{unmatched.length !== 1 ? 's' : ''} not in catalog
                    </div>
                    {showCreateMissingToggle && !createMissing && (
                      <Button
                        size="sm"
                        className="h-7 text-xs"
                        disabled={analyzing}
                        onClick={() => { setCreateMissing(true); runImport(true, { createMissing: true }); }}
                      >
                        Create all {unmatched.length} automatically
                      </Button>
                    )}
                    <Button
                      size="sm"
                      variant="outline"
                      className="h-7 text-xs bg-white"
                      onClick={() => startAddQueue()}
                      disabled={analyzing || medicineDialogOpen}
                    >
                      <Plus className="h-3.5 w-3.5 mr-1" />
                      Add missing
                    </Button>
                  </div>
                  <p className="text-[11px] text-amber-800/80">
                    Add each item here (category is required). After save, Preview runs again.
                    {allowPartialImport
                      ? 'Or import now — rows for these medicines are left out and can be imported later.'
                      : 'Import stays blocked until every name matches.'}
                  </p>
                  <div className="border border-amber-100 rounded-md bg-white max-h-48 overflow-y-auto divide-y divide-amber-50">
                    {unmatched.map((item) => (
                      <div key={unmatchedName(item)} className="flex items-center gap-2 px-2.5 py-1.5">
                        <div className="min-w-0 flex-1">
                          <div className="text-xs font-medium text-slate-800 truncate">
                            {unmatchedName(item)}
                          </div>
                          <div className="text-[10px] text-slate-400 truncate">
                            {[item.medicine_code, item.pack_size, item.manufacturer]
                              .filter(Boolean)
                              .join(' · ') || `Row ${item.row || '—'}`}
                          </div>
                        </div>
                        <Button
                          size="sm"
                          variant="outline"
                          className="h-7 text-[11px] shrink-0"
                          onClick={() => startAddQueue(item)}
                          disabled={analyzing || medicineDialogOpen}
                        >
                          <Plus className="h-3 w-3 mr-1" />
                          Add
                        </Button>
                      </div>
                    ))}
                  </div>
                </div>
              )}

              {otherErrors.length > 0 && (
                <div className="border border-red-100 rounded-lg overflow-hidden">
                  <div className="flex items-center gap-2 px-3 py-2 bg-red-50 text-red-700 text-xs font-semibold">
                    <AlertTriangle className="h-3.5 w-3.5" />
                    {(result?.error_count || otherErrors.length)} row{(result?.error_count || otherErrors.length) !== 1 ? 's' : ''} need fixing
                    {result?.error_count > otherErrors.length ? ` (showing ${otherErrors.length})` : ''}
                  </div>
                  <div className="max-h-40 overflow-y-auto divide-y divide-red-50">
                    {otherErrors.map((e, i) => (
                      <div key={i} className="flex items-start gap-2 px-3 py-1.5 text-xs">
                        <Badge variant="outline" className="text-[10px] shrink-0">row {e.row}</Badge>
                        <span className="text-slate-600">{e.message}</span>
                      </div>
                    ))}
                  </div>
                </div>
              )}

              {previewRows.length > 0 && (
                <div className="flex flex-wrap items-center gap-1.5 text-xs">
                  {[
                    ['all', `All rows (${previewRows.length})`],
                    ['ready', `Ready to import (${readyRows.length})`],
                    ['problems', `Problems / skipped (${problemRows.length})`],
                  ].map(([k, label]) => (
                    <button
                      key={k}
                      type="button"
                      onClick={() => setPreviewFilter(k)}
                      className={`px-2.5 py-1 rounded-full border ${previewFilter === k
                        ? 'bg-indigo-600 text-white border-indigo-600'
                        : 'bg-white text-slate-600 border-slate-200 hover:bg-slate-50'}`}
                    >
                      {label}
                    </button>
                  ))}
                </div>
              )}

              {visiblePreview.length > 0 && (
                <div className="border border-slate-200 rounded-lg overflow-hidden">
                  <div className="overflow-x-auto max-h-56">
                    <table className="w-full text-xs">
                      <thead className="sticky top-0 bg-slate-50">
                        <tr className="text-left text-[11px] text-slate-400 uppercase tracking-wider border-b">
                          <th className="py-2 px-3 w-14">Row</th>
                          <th className="py-2 px-3">Key</th>
                          <th className="py-2 px-3">Name</th>
                          {hasMatchInfo && <th className="py-2 px-3">Catalog match</th>}
                          {hasMatchInfo && <th className="py-2 px-3">Batch / qty</th>}
                          <th className="py-2 px-3 w-24">Status</th>
                        </tr>
                      </thead>
                      <tbody>
                        {visiblePreview.map((r, i) => (
                          <tr key={i} className="border-b border-slate-50 last:border-0">
                            <td className="py-1.5 px-3 text-slate-400 font-mono">{r.row}</td>
                            <td className="py-1.5 px-3 font-mono text-slate-600">{r.key ?? '—'}</td>
                            <td className="py-1.5 px-3 text-slate-700">
                              {r.name ?? '—'}
                              {r.message && !hasMatchInfo && (
                                <span className={`block text-[11px] ${r.status === 'error' ? 'text-red-500' : 'text-slate-400'}`}>
                                  {r.message}
                                </span>
                              )}
                            </td>
                            {hasMatchInfo && (
                              <td className="py-1.5 px-3 align-top">
                                {r.match_status && (
                                  <span className={`inline-block text-[10px] font-medium px-2 py-0.5 rounded border ${MATCH_META[r.match_status]?.cls || ''}`}>
                                    {MATCH_META[r.match_status]?.label || r.match_status}
                                  </span>
                                )}
                                {r.matched_code && (
                                  <span className="block text-[11px] text-slate-500 mt-0.5">
                                    <span className="font-mono">{r.matched_code}</span> · {r.matched_name}
                                  </span>
                                )}
                                {(r.warnings || []).map((w, wi) => (
                                  <span key={wi} className="block text-[11px] text-amber-700">{w}</span>
                                ))}
                                {r.message && !(r.warnings || []).includes(r.message) && r.message !== (r.warnings || []).join('; ') && (
                                  <span className={`block text-[11px] ${r.status === 'error' ? 'text-red-500' : 'text-slate-500'}`}>
                                    {r.message}
                                  </span>
                                )}
                              </td>
                            )}
                            {hasMatchInfo && (
                              <td className="py-1.5 px-3 align-top text-slate-600">
                                <span className="font-mono">{r.batch_number || '—'}</span>
                                {r.quantity != null && <span className="block text-[11px] text-slate-400">{r.quantity} tabs</span>}
                              </td>
                            )}
                            <td className="py-1.5 px-3">
                              <span className={`inline-block text-[10px] font-medium px-2 py-0.5 rounded border ${STATUS_STYLES[r.status] || ''}`}>
                                {STATUS_LABEL[r.status] || r.status}
                              </span>
                            </td>
                          </tr>
                        ))}
                      </tbody>
                    </table>
                  </div>
                  {hiddenCount > 0 && (
                    <div className="px-3 py-2 text-xs text-slate-500 bg-slate-50 border-t">
                      and {hiddenCount} more row{hiddenCount !== 1 ? 's' : ''}
                    </div>
                  )}
                </div>
              )}

              {done && (
                <div className="border border-emerald-100 bg-emerald-50/40 rounded-lg px-3 py-2 text-sm text-emerald-700 flex items-center gap-1.5">
                  <CheckCircle2 className="h-4 w-4" /> Import complete.
                </div>
              )}

              <div className="flex items-center justify-between gap-2 pt-2 border-t border-slate-100">
                {!done ? (
                  <>
                    <Button variant="outline" size="sm" onClick={() => setStep('mapping')}>Back</Button>
                    <div className="flex gap-2">
                      <Button
                        variant="outline"
                        size="sm"
                        onClick={() => handleClose(false)}
                        disabled={(importing || analyzing) && !backgroundRunning}
                      >
                        Cancel
                      </Button>
                      <Button
                        size="sm"
                        onClick={() => runImport(false)}
                        disabled={!canCommit || (!allowPartialImport && unmatched.length > 0)}
                      >
                        {importing && <Loader2 className="h-4 w-4 mr-2 animate-spin" />}
                        {partialCommit
                          ? `Import ${importableCount} matched row${importableCount !== 1 ? 's' : ''} (leave out ${leftOutCount})`
                          : commitLabel}
                      </Button>
                    </div>
                  </>
                ) : (
                  <>
                    <Button variant="outline" size="sm" onClick={reset}>Import Another</Button>
                    <Button size="sm" onClick={() => handleClose(false)}>Done</Button>
                  </>
                )}
              </div>
            </TabsContent>
          </div>
        </Tabs>
      </DialogContent>
    </Dialog>
    {showUnmatchedMedicines && (
      <QuickMedicineDialog
        open={medicineDialogOpen}
        onOpenChange={(v) => {
          setMedicineDialogOpen(v);
          if (!v && !analyzing) unmatchedQueueRef.current = [];
        }}
        prefill={medicinePrefill}
        lockName
        onCreated={handleMedicineCreated}
      />
    )}
    </>
  );
}

function SummaryStat({ label, value, color }) {
  return (
    <div className="rounded-lg border border-slate-200 px-3 py-2 text-center">
      <div className={`text-lg font-bold ${color}`}>{value ?? 0}</div>
      <div className="text-[11px] text-slate-400 uppercase tracking-wider">{label}</div>
    </div>
  );
}
