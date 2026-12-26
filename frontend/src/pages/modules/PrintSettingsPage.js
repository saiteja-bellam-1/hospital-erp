import React, { useCallback, useEffect, useMemo, useState } from 'react';
import { Link } from 'react-router-dom';
import axios from 'axios';
import { useQueryClient } from '@tanstack/react-query';
import { Card, CardContent, CardHeader, CardTitle } from '../../components/ui/card';
import { Button } from '../../components/ui/button';
import { Input } from '../../components/ui/input';
import { Label } from '../../components/ui/label';
import { Tabs, TabsContent, TabsList, TabsTrigger } from '../../components/ui/tabs';
import { useToast } from '../../hooks/use-toast';
import { useAuth } from '../../contexts/AuthContext';
import { Printer, Save, ArrowLeft, Eye, ChevronUp, ChevronDown, Receipt, FileText, LayoutTemplate, Users, Tag, Palette, RotateCcw, Minus, Plus, Crosshair } from 'lucide-react';
import { invalidatePdfPrintSettingsCache, resolveIncludeHeaderForReport, resolveIncludeFooterForReport } from '../../hooks/usePdfPrintSettings';
import PrintSettingsPreviewDialog from '../../components/PrintSettingsPreviewDialog';
import LabelSettingsFields from '../../components/LabelSettingsFields';
import { forgetLabelPrintLayout } from '../../utils/labelPrintLayout';
import { printPdfFromUrl } from '../../utils/printPdf';
import BlankRxFormatsCard, { blankRxFormatsError } from '../../components/BlankRxFormatsCard';
import { errorDetail } from '../../utils/apiErrors';
import PdfLayoutDiagram from '../../components/PdfLayoutDiagram';

const MODULE_ORDER = ['outpatient', 'laboratory', 'billing', 'inpatient', 'pharmacy'];
const FOOTER_MODULE_ORDER = ['outpatient', 'laboratory'];
const MODULE_LABELS = {
  outpatient: 'Outpatient',
  laboratory: 'Laboratory',
  billing: 'Billing',
  inpatient: 'Inpatient',
  pharmacy: 'Pharmacy',
};

const DEFAULT_LAB_LABELS = {
  width_mm: 50, height_mm: 30, labels_per_row: 1, labels_per_column: 1,
  margin_top_mm: 2, margin_left_mm: 2, gutter_mm: 2, sheet_mode: 'thermal',
  sheet_width_mm: 210, sheet_height_mm: 297, show_lab_name: true, lab_name_override: null,
  dpi: 203,
};

const DEFAULT_PHARMACY_LABELS = {
  width_mm: 38, height_mm: 25, labels_per_row: 1, labels_per_column: 1,
  margin_top_mm: 2, margin_left_mm: 2, gutter_mm: 2, sheet_mode: 'thermal',
  sheet_width_mm: 210, sheet_height_mm: 297, show_lab_name: false, lab_name_override: null,
  dpi: 203,
};

const DEFAULT_OUTPATIENT_LABELS = {
  width_mm: 70, height_mm: 40, labels_per_row: 1, labels_per_column: 1,
  margin_top_mm: 2, margin_left_mm: 2, gutter_mm: 2, sheet_mode: 'thermal',
  sheet_width_mm: 210, sheet_height_mm: 297, show_lab_name: false, lab_name_override: null,
  dpi: 203,
};

const LABEL_SIZE_SECTIONS = [
  {
    key: 'patient_file_label_settings',
    kind: 'patient_file',
    title: 'Outpatient',
    hint: 'Patient file stickers from reception and appointments.',
    defaults: DEFAULT_OUTPATIENT_LABELS,
  },
  {
    key: 'lab_label_settings',
    kind: 'lab',
    title: 'Laboratory',
    hint: 'Sample tube labels.',
    defaults: DEFAULT_LAB_LABELS,
    showLabName: true,
  },
  {
    key: 'pharmacy_label_settings',
    kind: 'pharmacy',
    title: 'Pharmacy',
    hint: 'Medicine and batch stickers.',
    defaults: DEFAULT_PHARMACY_LABELS,
  },
];

function mergeLabelSettings(defaults, raw) {
  if (!raw || typeof raw !== 'object') return { ...defaults };
  return { ...defaults, ...raw };
}

const DEFAULT_PDF_LAYOUT = {
  typeface: 'helvetica',
  size: 'standard',
  accent: 'black',
  paper: 'a4',
  margins: 'standard',
  spacing: 'standard',
  padding: 'standard',
  line_spacing: 'standard',
  title_align: 'center',
  body_align: 'left',
  number_align: 'right',
  offset_x_mm: 0,
  offset_y_mm: 0,
  continuation_top_mm: 0,
  sections: {
    bill: {
      phone: true, address: true, referral: true, token: true, item_code: true, amount_in_words: true,
      quantity: false, email: false, aadhaar: false, blood_group: false, abha: false,
      emergency_contact: false, gstin: false,
    },
    prescription: {
      phone: true, address: true, referral: true, diagnosis: true, medicines: true, instructions: true, signature: true,
      email: false, aadhaar: false, abha: false, emergency_contact: false, allergies: false, medicine_notes: false,
    },
    lab_report: {
      reference_range: true, remarks: true, method: true,
      email: false, aadhaar: false, blood_group: false, abha: false, emergency_contact: false, sample_type: false,
    },
  },
};

const PDF_LAYOUT_CATALOG = {
  typefaces: [
    { value: 'helvetica', label: 'Helvetica', description: 'Current print face.' },
    { value: 'times', label: 'Times', description: 'Serif face for a more formal look.' },
  ],
  sizes: [
    { value: 'compact', label: 'Compact', description: 'Slightly smaller type.' },
    { value: 'standard', label: 'Standard', description: 'Current type size.' },
    { value: 'large', label: 'Large', description: 'Easier to read on the page.' },
  ],
  accents: [
    { value: 'black', label: 'Black', swatch: '#111111' },
    { value: 'navy', label: 'Navy', swatch: '#1B3A4B' },
    { value: 'teal', label: 'Teal', swatch: '#0E6B6B' },
    { value: 'maroon', label: 'Maroon', swatch: '#6E2430' },
  ],
  papers: [
    { value: 'a4', label: 'A4', description: 'Current paper size.' },
    { value: 'letter', label: 'Letter', description: 'US Letter (8.5 × 11 in).' },
  ],
  margins: [
    { value: 'compact', label: 'Narrow', description: 'More content on the page.' },
    { value: 'standard', label: 'Standard', description: 'Current margins.' },
    { value: 'wide', label: 'Wide', description: 'More space around the content.' },
  ],
  spacings: [
    { value: 'tight', label: 'Tight', description: 'Less space between blocks.' },
    { value: 'standard', label: 'Standard', description: 'Current space between blocks.' },
    { value: 'roomy', label: 'Roomy', description: 'More space between blocks.' },
  ],
  paddings: [
    { value: 'tight', label: 'Tight', description: 'Text sits closer to the box edge.' },
    { value: 'standard', label: 'Standard', description: 'Current padding inside tables.' },
    { value: 'roomy', label: 'Roomy', description: 'More air inside each row.' },
  ],
  line_spacings: [
    { value: 'tight', label: 'Tight', description: 'Lines sit closer together.' },
    { value: 'standard', label: 'Standard', description: 'Current line spacing.' },
    { value: 'open', label: 'Open', description: 'More space between lines.' },
  ],
  aligns: [
    { value: 'left', label: 'Left' },
    { value: 'center', label: 'Centre' },
    { value: 'right', label: 'Right' },
  ],
  number_aligns: [
    { value: 'right', label: 'Right', description: 'Amounts line up on the decimal point.' },
    { value: 'center', label: 'Centre' },
    { value: 'left', label: 'Left' },
  ],
  offset_limit_mm: 20,
  continuation_top_limit_mm: 80,
  sections: [
    {
      group: 'bill',
      label: 'Bills',
      hint: 'OPD bills, lab bills, and inpatient bills. Token and item code apply to OPD and lab bills.',
      fields: [
        { key: 'phone', label: 'Patient phone' },
        { key: 'address', label: 'Patient address' },
        { key: 'referral', label: 'Doctor or referral' },
        { key: 'token', label: 'Token number' },
        { key: 'item_code', label: 'Item code column' },
        { key: 'amount_in_words', label: 'Amount in words' },
        { key: 'quantity', label: 'Quantity column', optional: true },
        { key: 'email', label: 'Patient email', optional: true },
        { key: 'aadhaar', label: 'Aadhaar', optional: true },
        { key: 'blood_group', label: 'Blood group', optional: true },
        { key: 'abha', label: 'ABHA ID', optional: true },
        { key: 'emergency_contact', label: 'Emergency contact', optional: true },
        { key: 'gstin', label: 'Patient GSTIN', optional: true },
      ],
    },
    {
      group: 'prescription',
      label: 'Prescriptions',
      hint: 'Vitals stay on the Prescription tab. These switches cover the other blocks.',
      fields: [
        { key: 'phone', label: 'Patient phone' },
        { key: 'address', label: 'Patient address' },
        { key: 'referral', label: 'Referred by' },
        { key: 'diagnosis', label: 'Diagnosis' },
        { key: 'medicines', label: 'Medicines' },
        { key: 'instructions', label: 'Instructions and follow-up' },
        { key: 'signature', label: 'Doctor signature' },
        { key: 'email', label: 'Patient email', optional: true },
        { key: 'aadhaar', label: 'Aadhaar', optional: true },
        { key: 'abha', label: 'ABHA ID', optional: true },
        { key: 'emergency_contact', label: 'Emergency contact', optional: true },
        { key: 'allergies', label: 'Allergies', optional: true },
        { key: 'medicine_notes', label: 'Notes under each medicine', optional: true },
      ],
    },
    {
      group: 'lab_report',
      label: 'Lab reports',
      hint: 'Single and combined reports. Patient details and the result value always print.',
      fields: [
        { key: 'reference_range', label: 'Biological reference range' },
        { key: 'remarks', label: 'Parameter remarks' },
        { key: 'method', label: 'Method column' },
        { key: 'email', label: 'Patient email', optional: true },
        { key: 'aadhaar', label: 'Aadhaar', optional: true },
        { key: 'blood_group', label: 'Blood group', optional: true },
        { key: 'abha', label: 'ABHA ID', optional: true },
        { key: 'emergency_contact', label: 'Emergency contact', optional: true },
        { key: 'sample_type', label: 'Sample type', optional: true },
      ],
    },
  ],
};

// Round to 0.1 mm and clamp; blanks and junk become 0 (same as the server).
function clampMm(value, low, high) {
  const n = parseFloat(value);
  if (!Number.isFinite(n)) return 0;
  return Math.round(Math.min(Math.max(n, low), high) * 10) / 10;
}

const NUMBER_ALIGNS = ['left', 'center', 'right'];

function mergePdfLayout(raw) {
  const sections = {};
  Object.entries(DEFAULT_PDF_LAYOUT.sections).forEach(([group, fields]) => {
    sections[group] = { ...fields, ...(raw?.sections?.[group] || {}) };
  });
  return {
    typeface: raw?.typeface || DEFAULT_PDF_LAYOUT.typeface,
    size: raw?.size || DEFAULT_PDF_LAYOUT.size,
    accent: raw?.accent || DEFAULT_PDF_LAYOUT.accent,
    paper: raw?.paper || DEFAULT_PDF_LAYOUT.paper,
    margins: raw?.margins || DEFAULT_PDF_LAYOUT.margins,
    spacing: raw?.spacing || DEFAULT_PDF_LAYOUT.spacing,
    padding: raw?.padding || DEFAULT_PDF_LAYOUT.padding,
    line_spacing: raw?.line_spacing || DEFAULT_PDF_LAYOUT.line_spacing,
    title_align: raw?.title_align || DEFAULT_PDF_LAYOUT.title_align,
    body_align: raw?.body_align || DEFAULT_PDF_LAYOUT.body_align,
    number_align: NUMBER_ALIGNS.includes(raw?.number_align) ? raw.number_align : DEFAULT_PDF_LAYOUT.number_align,
    offset_x_mm: clampMm(raw?.offset_x_mm, -20, 20),
    offset_y_mm: clampMm(raw?.offset_y_mm, -20, 20),
    continuation_top_mm: clampMm(raw?.continuation_top_mm, 0, 80),
    sections,
  };
}

const OVERRIDE_OPTIONS = [
  { value: 'inherit', label: 'Default' },
  { value: 'on', label: 'On' },
  { value: 'off', label: 'Off' },
];

const DEFAULT_VITAL_FIELDS = [
  'height', 'weight', 'blood_pressure', 'heart_rate', 'temperature', 'respiratory_rate', 'spo2',
];

const FALLBACK_VITAL_CATALOG = [
  { key: 'height', label: 'Height', unit: 'cms' },
  { key: 'weight', label: 'Weight', unit: 'Kg' },
  { key: 'blood_pressure', label: 'Blood Pressure', unit: '' },
  { key: 'heart_rate', label: 'Pulse', unit: '/min' },
  { key: 'temperature', label: 'Temperature', unit: '°F' },
  { key: 'respiratory_rate', label: 'Resp. Rate', unit: '/min' },
  { key: 'spo2', label: 'SpO2', unit: '%' },
  { key: 'bmi', label: 'BMI', unit: '' },
  { key: 'pain_scale', label: 'Pain Score', unit: '' },
];

const VITALS_LAYOUT_OPTIONS = [
  {
    value: 'show',
    label: 'Show vitals',
    description: 'Print selected vitals on the Rx.',
  },
  {
    value: 'blank',
    label: 'Leave blank',
    description: 'Reserve space for pre-printed stationery.',
  },
  {
    value: 'remove',
    label: 'Remove area',
    description: 'Medicines use the full page width.',
  },
];

const VITALS_POSITION_OPTIONS = [
  {
    value: 'left',
    label: 'Left',
    description: 'Column beside medicines.',
  },
  {
    value: 'right',
    label: 'Right',
    description: 'Column beside medicines.',
  },
  {
    value: 'top',
    label: 'Top',
    description: 'Horizontal strip above medicines.',
  },
];

const VitalsPlacementSketch = ({ position }) => {
  const bar = 'bg-foreground/70 rounded-[1px]';
  const meds = 'bg-muted-foreground/25 rounded-[1px]';
  return (
    <div
      className="h-10 w-14 shrink-0 rounded border border-border bg-background p-1 flex gap-0.5"
      aria-hidden="true"
    >
      {position === 'left' ? (
        <>
          <div className={`${bar} w-[28%] h-full`} />
          <div className={`${meds} flex-1 h-full`} />
        </>
      ) : null}
      {position === 'right' ? (
        <>
          <div className={`${meds} flex-1 h-full`} />
          <div className={`${bar} w-[28%] h-full`} />
        </>
      ) : null}
      {position === 'top' ? (
        <div className="flex flex-col gap-0.5 w-full h-full">
          <div className={`${bar} h-[30%] w-full`} />
          <div className={`${meds} flex-1 w-full`} />
        </div>
      ) : null}
    </div>
  );
};

const OptionCard = ({ name, value, checked, onChange, label, description, leading }) => (
  <label
    className={`flex h-full min-h-[5.5rem] cursor-pointer items-start gap-3 rounded-lg border p-3 transition-colors ${
      checked ? 'border-primary/50 bg-muted/40' : 'border-border hover:bg-muted/20'
    }`}
  >
    <input
      type="radio"
      name={name}
      className="mt-1 h-4 w-4 shrink-0"
      checked={checked}
      onChange={onChange}
      value={value}
    />
    {leading || null}
    <div className="min-w-0 flex-1">
      <p className="text-sm font-medium leading-5">{label}</p>
      <p className="mt-1 text-xs leading-4 text-muted-foreground">{description}</p>
    </div>
  </label>
);

const BILL_PREVIEW_ROWS = {
  detailed: [
    ['Total Amt', '1500.00'],
    ['Discount', '100.00'],
    ['Net Total', '1400.00'],
    ['Paid Amt', '1400.00'],
    ['Balance', '0.00'],
  ],
  simple: [
    ['Sub Total', '1500.00'],
    ['Discount', '100.00'],
    ['Total Amt', '1400.00'],
  ],
};

const BillSummaryPreview = ({ detailed }) => {
  const rows = detailed ? BILL_PREVIEW_ROWS.detailed : BILL_PREVIEW_ROWS.simple;
  return (
    <div className="flex-1 flex flex-col border rounded-lg p-3 bg-white text-sm font-mono w-full min-h-[11rem]">
      <p className="text-xs font-sans font-medium text-muted-foreground mb-2">Payment summary preview</p>
      {rows.map(([label, value]) => (
        <div key={label} className="flex justify-between gap-6 py-0.5">
          <span className="font-semibold">{label}</span>
          <span>{value}</span>
        </div>
      ))}
      <p className="text-[10px] font-sans text-muted-foreground mt-auto border-t pt-2">
        Amount in words uses net total (Total − Discount) on printed bills.
      </p>
    </div>
  );
};

const DocumentOverrideTable = ({ groups, overrides, onChange, namePrefix, onPreview }) => (
  <div className="space-y-4">
    {groups.map((group) => (
      <div key={`${namePrefix}-${group.module}`}>
        <h3 className="text-sm font-semibold text-foreground mb-2">{group.label}</h3>
        <div className="border rounded-lg overflow-x-auto">
          <table className="w-full text-sm">
            <thead className="bg-muted/50">
              <tr>
                <th className="text-left px-3 py-2 font-medium">Document</th>
                {OVERRIDE_OPTIONS.map((opt) => (
                  <th key={opt.value} className="text-center px-3 py-2 font-medium">
                    {opt.label}
                  </th>
                ))}
                <th className="text-center px-3 py-2 font-medium">Preview</th>
              </tr>
            </thead>
            <tbody>
              {group.items.map((item) => {
                const current = overrides[item.key] || 'inherit';
                return (
                  <tr key={item.key} className="border-t">
                    <td className="px-3 py-2">{item.label}</td>
                    {OVERRIDE_OPTIONS.map((opt) => (
                      <td key={opt.value} className="text-center px-3 py-2">
                        <input
                          type="radio"
                          name={`${namePrefix}-${item.key}`}
                          checked={current === opt.value}
                          onChange={() => onChange(item.key, opt.value)}
                          aria-label={`${item.label} — ${opt.label}`}
                        />
                      </td>
                    ))}
                    <td className="text-center px-3 py-2">
                      <Button
                        type="button"
                        variant="ghost"
                        size="sm"
                        className="h-8 w-8 p-0"
                        onClick={() => onPreview(item.key, item.label)}
                        aria-label={`Preview ${item.label}`}
                      >
                        <Eye className="h-4 w-4" />
                      </Button>
                    </td>
                  </tr>
                );
              })}
            </tbody>
          </table>
        </div>
      </div>
    ))}
  </div>
);

const PrintSettingsPage = () => {
  const { user } = useAuth();
  const { toast } = useToast();
  const queryClient = useQueryClient();
  const [loading, setLoading] = useState(true);
  const [saving, setSaving] = useState(false);
  const [settingsTab, setSettingsTab] = useState('bills');
  const [includeHeaderOnPdfs, setIncludeHeaderOnPdfs] = useState(true);
  const [includeFooterOnPdfs, setIncludeFooterOnPdfs] = useState(true);
  const [detailedBillingOnPdfs, setDetailedBillingOnPdfs] = useState(true);
  const [prescriptionVitalsLayout, setPrescriptionVitalsLayout] = useState('show');
  const [prescriptionVitalsPosition, setPrescriptionVitalsPosition] = useState('left');
  const [prescriptionVitalsColumnWidthIn, setPrescriptionVitalsColumnWidthIn] = useState(1.75);
  const [prescriptionVitalsColumnWidthMinIn, setPrescriptionVitalsColumnWidthMinIn] = useState(0.5);
  const [prescriptionVitalsColumnWidthMaxIn, setPrescriptionVitalsColumnWidthMaxIn] = useState(2.86);
  const [prescriptionVitalFields, setPrescriptionVitalFields] = useState(DEFAULT_VITAL_FIELDS);
  const [prescriptionVitalCatalog, setPrescriptionVitalCatalog] = useState([]);
  const [blankRxFormats, setBlankRxFormats] = useState([]);
  const [blankRxSections, setBlankRxSections] = useState([]);
  const [blankRxFormatsMax, setBlankRxFormatsMax] = useState(8);
  const [letterheadGapMm, setLetterheadGapMm] = useState(35);
  const [footerGapMm, setFooterGapMm] = useState(0);
  const [reportCatalog, setReportCatalog] = useState([]);
  const [footerReportCatalog, setFooterReportCatalog] = useState([]);
  const [overrides, setOverrides] = useState({});
  const [footerOverrides, setFooterOverrides] = useState({});
  const [previewOpen, setPreviewOpen] = useState(false);
  const [previewReport, setPreviewReport] = useState({ key: 'opd_bill', label: 'OPD Bill' });
  const [labelSettings, setLabelSettings] = useState(() => (
    Object.fromEntries(LABEL_SIZE_SECTIONS.map((section) => [section.key, { ...section.defaults }]))
  ));
  const [savingLabelKey, setSavingLabelKey] = useState(null);
  const [pdfLayout, setPdfLayout] = useState(DEFAULT_PDF_LAYOUT);
  const [savedPdfLayout, setSavedPdfLayout] = useState(DEFAULT_PDF_LAYOUT);
  const [calibrating, setCalibrating] = useState(false);
  const [layoutCatalog, setLayoutCatalog] = useState(PDF_LAYOUT_CATALOG);

  const roles = user?.roles || [user?.role];
  const canEdit = roles.some((r) =>
    ['super_admin', 'hospital_admin', 'receptionist'].includes(r)
  );

  const draftSettings = useMemo(() => ({
    includeHeaderOnPdfs,
    includeFooterOnPdfs,
    detailedBillingOnPdfs,
    prescriptionIncludeVitals: prescriptionVitalsLayout === 'show',
    prescriptionVitalsLayout,
    prescriptionVitalsPosition,
    prescriptionVitalsColumnWidthIn,
    prescriptionVitalFields,
    letterheadGapMm,
    footerGapMm,
    overrides,
    footerOverrides,
    pdfLayout: mergePdfLayout(pdfLayout),
    resolveIncludeHeader: (reportType) =>
      resolveIncludeHeaderForReport(
        { include_header_on_pdfs: includeHeaderOnPdfs, report_header_overrides: overrides },
        reportType
      ),
    resolveIncludeFooter: (reportType) =>
      resolveIncludeFooterForReport(
        { include_footer_on_pdfs: includeFooterOnPdfs, report_footer_overrides: footerOverrides },
        reportType
      ),
  }), [
    includeHeaderOnPdfs,
    includeFooterOnPdfs,
    detailedBillingOnPdfs,
    prescriptionVitalsLayout,
    prescriptionVitalsPosition,
    prescriptionVitalsColumnWidthIn,
    prescriptionVitalFields,
    letterheadGapMm,
    footerGapMm,
    overrides,
    footerOverrides,
    pdfLayout,
  ]);

  const openPreview = useCallback((key, label, blankRx = null) => {
    setPreviewReport({ key, label, blankRx });
    setPreviewOpen(true);
  }, []);

  useEffect(() => {
    const load = async () => {
      try {
        const res = await axios.get('/api/hospital/print-settings');
        setIncludeHeaderOnPdfs(res.data.include_header_on_pdfs !== false);
        setIncludeFooterOnPdfs(res.data.include_footer_on_pdfs !== false);
        setDetailedBillingOnPdfs(res.data.detailed_billing_on_pdfs !== false);
        const layout = res.data.prescription_vitals_layout
          || (res.data.prescription_include_vitals === false ? 'blank' : 'show');
        setPrescriptionVitalsLayout(['show', 'blank', 'remove'].includes(layout) ? layout : 'show');
        const position = res.data.prescription_vitals_position || 'left';
        setPrescriptionVitalsPosition(['left', 'right', 'top'].includes(position) ? position : 'left');
        setPrescriptionVitalsColumnWidthIn(res.data.prescription_vitals_column_width_in ?? 1.75);
        setPrescriptionVitalsColumnWidthMinIn(res.data.prescription_vitals_column_width_min_in ?? 0.5);
        setPrescriptionVitalsColumnWidthMaxIn(res.data.prescription_vitals_column_width_max_in ?? 2.86);
        setPrescriptionVitalFields(
          Array.isArray(res.data.prescription_vital_fields) && res.data.prescription_vital_fields.length
            ? res.data.prescription_vital_fields
            : DEFAULT_VITAL_FIELDS
        );
        setPrescriptionVitalCatalog(res.data.prescription_vital_catalog || []);
        setBlankRxFormats(res.data.blank_rx_formats || []);
        setBlankRxSections(res.data.blank_rx_sections || []);
        setBlankRxFormatsMax(res.data.blank_rx_formats_max || 8);
        setLetterheadGapMm(res.data.letterhead_gap_mm ?? 35);
        setFooterGapMm(res.data.footer_gap_mm ?? 0);
        setReportCatalog(res.data.report_catalog || []);
        setFooterReportCatalog(res.data.footer_report_catalog || []);
        setOverrides(res.data.report_header_overrides || {});
        setFooterOverrides(res.data.report_footer_overrides || {});
        setPdfLayout(mergePdfLayout(res.data.pdf_layout));
        setSavedPdfLayout(mergePdfLayout(res.data.pdf_layout));
        if (res.data.pdf_layout_catalog) setLayoutCatalog(res.data.pdf_layout_catalog);
        setLabelSettings((prev) => {
          const next = { ...prev };
          LABEL_SIZE_SECTIONS.forEach((section) => {
            next[section.key] = mergeLabelSettings(section.defaults, res.data[section.key]);
          });
          return next;
        });
      } catch {
        toast({
          variant: 'destructive',
          title: 'Error',
          description: 'Failed to load print settings',
        });
      } finally {
        setLoading(false);
      }
    };
    load();
  }, [toast]);

  const groupedCatalog = useMemo(() => {
    const groups = {};
    reportCatalog.forEach((item) => {
      const mod = item.module || 'other';
      if (!groups[mod]) groups[mod] = [];
      groups[mod].push(item);
    });
    return MODULE_ORDER.filter((m) => groups[m]?.length).map((m) => ({
      module: m,
      label: MODULE_LABELS[m] || m,
      items: groups[m],
    }));
  }, [reportCatalog]);

  const groupedFooterCatalog = useMemo(() => {
    const groups = {};
    footerReportCatalog.forEach((item) => {
      const mod = item.module || 'other';
      if (!groups[mod]) groups[mod] = [];
      groups[mod].push(item);
    });
    return FOOTER_MODULE_ORDER.filter((m) => groups[m]?.length).map((m) => ({
      module: m,
      label: MODULE_LABELS[m] || m,
      items: groups[m],
    }));
  }, [footerReportCatalog]);

  const setOverride = (key, value) => {
    setOverrides((prev) => {
      const next = { ...prev };
      if (value === 'inherit') delete next[key];
      else next[key] = value;
      return next;
    });
  };

  const setFooterOverride = (key, value) => {
    setFooterOverrides((prev) => {
      const next = { ...prev };
      if (value === 'inherit') delete next[key];
      else next[key] = value;
      return next;
    });
  };

  const toggleVitalField = (key) => {
    setPrescriptionVitalFields((prev) => {
      if (prev.includes(key)) {
        if (prev.length <= 1) return prev;
        return prev.filter((k) => k !== key);
      }
      const catalogKeys = (prescriptionVitalCatalog.length
        ? prescriptionVitalCatalog
        : FALLBACK_VITAL_CATALOG
      ).map((item) => item.key);
      const next = [...prev, key];
      return catalogKeys.filter((k) => next.includes(k));
    });
  };

  const moveVitalField = (key, direction) => {
    setPrescriptionVitalFields((prev) => {
      const idx = prev.indexOf(key);
      if (idx < 0) return prev;
      const swapWith = idx + direction;
      if (swapWith < 0 || swapWith >= prev.length) return prev;
      const next = [...prev];
      [next[idx], next[swapWith]] = [next[swapWith], next[idx]];
      return next;
    });
  };

  const saveOneLabel = async (section) => {
    setSavingLabelKey(section.key);
    try {
      const res = await axios.put('/api/hospital/print-settings', {
        [section.key]: labelSettings[section.key],
      });
      setLabelSettings((prev) => ({
        ...prev,
        [section.key]: mergeLabelSettings(section.defaults, res.data?.[section.key]),
      }));
      forgetLabelPrintLayout(section.kind);
      invalidatePdfPrintSettingsCache();
      queryClient.invalidateQueries({ queryKey: ['hospital-print-settings'] });
      toast({
        title: `${section.title} size saved`,
        description: 'Every computer on this hospital uses this sticker size.',
      });
    } catch (err) {
      toast({
        variant: 'destructive',
        title: 'Error',
        description: err.response?.data?.detail || `Failed to save ${section.title} size`,
      });
    } finally {
      setSavingLabelKey(null);
    }
  };

  const handleSave = async () => {
    const gap = parseFloat(letterheadGapMm);
    if (Number.isNaN(gap) || gap < 0 || gap > 80) {
      toast({
        variant: 'destructive',
        title: 'Invalid gap',
        description: 'Letterhead gap must be between 0 and 80 mm',
      });
      return;
    }
    const footerGap = parseFloat(footerGapMm);
    if (Number.isNaN(footerGap) || footerGap < 0 || footerGap > 80) {
      toast({
        variant: 'destructive',
        title: 'Invalid gap',
        description: 'Footer gap must be between 0 and 80 mm',
      });
      return;
    }
    const widthIn = parseFloat(prescriptionVitalsColumnWidthIn);
    const needsColumnWidth = prescriptionVitalsLayout !== 'remove' && prescriptionVitalsPosition !== 'top';
    if (
      needsColumnWidth
      && (
        Number.isNaN(widthIn)
        || widthIn < prescriptionVitalsColumnWidthMinIn
        || widthIn > prescriptionVitalsColumnWidthMaxIn
      )
    ) {
      toast({
        variant: 'destructive',
        title: 'Invalid column width',
        description: `Vitals column width must be between ${prescriptionVitalsColumnWidthMinIn} and ${prescriptionVitalsColumnWidthMaxIn} inches`,
      });
      return;
    }
    if (prescriptionVitalFields.length === 0) {
      toast({
        variant: 'destructive',
        title: 'Select vitals',
        description: 'Choose at least one vital for collection and display.',
      });
      return;
    }
    const blankRxError = blankRxFormatsError(blankRxFormats);
    if (blankRxError) {
      toast({ variant: 'destructive', title: 'Check blank Rx formats', description: blankRxError });
      return;
    }
    setSaving(true);
    const layoutToSave = mergePdfLayout(pdfLayout);
    try {
      await axios.put('/api/hospital/print-settings', {
        include_header_on_pdfs: includeHeaderOnPdfs,
        include_footer_on_pdfs: includeFooterOnPdfs,
        detailed_billing_on_pdfs: detailedBillingOnPdfs,
        prescription_vitals_layout: prescriptionVitalsLayout,
        prescription_vitals_position: prescriptionVitalsPosition,
        prescription_vitals_column_width_in: Number.isNaN(widthIn) ? 1.75 : widthIn,
        prescription_vital_fields: prescriptionVitalFields,
        ...(blankRxFormats.length ? { blank_rx_formats: blankRxFormats } : {}),
        letterhead_gap_mm: gap,
        footer_gap_mm: footerGap,
        report_header_overrides: overrides,
        report_footer_overrides: footerOverrides,
        pdf_layout: layoutToSave,
        patient_file_label_settings: labelSettings.patient_file_label_settings,
        lab_label_settings: labelSettings.lab_label_settings,
        pharmacy_label_settings: labelSettings.pharmacy_label_settings,
      });
      setPdfLayout(layoutToSave);
      setSavedPdfLayout(layoutToSave);
      LABEL_SIZE_SECTIONS.forEach((section) => forgetLabelPrintLayout(section.kind));
      invalidatePdfPrintSettingsCache();
      queryClient.invalidateQueries({ queryKey: ['hospital-vitals-config'] });
      queryClient.invalidateQueries({ queryKey: ['hospital-print-settings'] });
      toast({ title: 'Saved', description: 'Customisations updated' });
    } catch (err) {
      toast({
        variant: 'destructive',
        title: 'Error',
        description: errorDetail(err, 'Failed to save print settings'),
      });
    } finally {
      setSaving(false);
    }
  };

  const setLayoutField = (key, value) => {
    setPdfLayout((prev) => ({ ...prev, [key]: value }));
  };

  const offsetLimit = Number(layoutCatalog.offset_limit_mm) || 20;
  const continuationLimit = Number(layoutCatalog.continuation_top_limit_mm) || 80;
  const layoutDirty = JSON.stringify(mergePdfLayout(pdfLayout)) !== JSON.stringify(savedPdfLayout);

  const nudgeOffset = (key, delta) => {
    setPdfLayout((prev) => ({
      ...prev,
      [key]: clampMm(clampMm(prev[key], -offsetLimit, offsetLimit) + delta, -offsetLimit, offsetLimit),
    }));
  };

  const commitMm = (key, low, high) => {
    setPdfLayout((prev) => ({ ...prev, [key]: clampMm(prev[key], low, high) }));
  };

  const printCalibrationPage = async () => {
    setCalibrating(true);
    const onError = (message) => toast({
      variant: 'destructive',
      title: 'Could not open test page',
      description: typeof message === 'string' ? message : 'Failed to generate the alignment test page',
    });
    try {
      const res = await axios.post(
        '/api/hospital/print-settings/calibration',
        {
          pdf_layout: mergePdfLayout(pdfLayout),
          include_header_on_pdfs: includeHeaderOnPdfs,
          letterhead_gap_mm: clampMm(letterheadGapMm, 0, 80),
          footer_gap_mm: clampMm(footerGapMm, 0, 80),
        },
        { responseType: 'blob' }
      );
      const url = URL.createObjectURL(new Blob([res.data], { type: 'application/pdf' }));
      await printPdfFromUrl(url, { onError });
      setTimeout(() => {
        try { URL.revokeObjectURL(url); } catch (_) { /* ignore */ }
      }, 60_000);
    } catch (err) {
      let message = 'Failed to generate the alignment test page';
      const data = err.response?.data;
      if (data instanceof Blob) {
        try {
          const parsed = JSON.parse(await data.text());
          if (typeof parsed.detail === 'string') message = parsed.detail;
        } catch (_) { /* ignore */ }
      }
      onError(message);
    } finally {
      setCalibrating(false);
    }
  };

  const setLayoutSection = (group, key, checked) => {
    setPdfLayout((prev) => ({
      ...prev,
      sections: {
        ...prev.sections,
        [group]: { ...(prev.sections?.[group] || {}), [key]: checked },
      },
    }));
  };

  if (!canEdit) {
    return (
      <p className="text-sm text-muted-foreground">
        You do not have permission to edit customisations.
      </p>
    );
  }

  const catalog = prescriptionVitalCatalog.length ? prescriptionVitalCatalog : FALLBACK_VITAL_CATALOG;
  const byKey = Object.fromEntries(catalog.map((item) => [item.key, item]));
  const selectedRows = prescriptionVitalFields.map((key) => byKey[key]).filter(Boolean);
  const unselectedRows = catalog.filter((item) => !prescriptionVitalFields.includes(item.key));

  return (
    <div className="space-y-6 min-w-0">
      <div className="flex flex-wrap items-start justify-between gap-3">
        <div className="flex items-start gap-3 min-w-0">
          <Link
            to="/dashboard"
            className="text-muted-foreground hover:text-foreground shrink-0 mt-1"
            aria-label="Back to dashboard"
          >
            <ArrowLeft className="h-5 w-5" />
          </Link>
          <div className="min-w-0">
            <h1 className="text-2xl font-bold flex items-center gap-2">
              <Printer className="h-6 w-6 shrink-0" />
              Customisations
            </h1>
            <p className="text-sm text-muted-foreground mt-1 max-w-xl">
              Style, paper, and which blocks print. Today’s PDFs stay as they are until you change them.
              Letterhead, vitals, and sticker sizes are on the other tabs.
            </p>
          </div>
        </div>
        <Button
          type="button"
          variant="outline"
          className="shrink-0"
          onClick={() => openPreview('opd_bill', 'OPD Bill')}
          disabled={loading}
        >
          <Eye className="h-4 w-4 mr-2" />
          Preview bill
        </Button>
      </div>

      {loading ? (
        <p className="text-sm text-muted-foreground">Loading…</p>
      ) : (
        <>
          <Tabs value={settingsTab} onValueChange={setSettingsTab} className="w-full">
            <TabsList className="grid w-full grid-cols-2 sm:grid-cols-4 lg:grid-cols-7 h-auto gap-1">
              <TabsTrigger value="style" className="gap-1.5 text-xs sm:text-sm">
                <Palette className="h-4 w-4 shrink-0" /> Style
              </TabsTrigger>
              <TabsTrigger value="bills" className="gap-1.5 text-xs sm:text-sm">
                <Receipt className="h-4 w-4 shrink-0" /> Bills
              </TabsTrigger>
              <TabsTrigger value="letterhead" className="gap-1.5 text-xs sm:text-sm">
                <LayoutTemplate className="h-4 w-4 shrink-0" /> Letterhead
              </TabsTrigger>
              <TabsTrigger value="prescription" className="gap-1.5 text-xs sm:text-sm">
                <FileText className="h-4 w-4 shrink-0" /> Prescription
              </TabsTrigger>
              <TabsTrigger value="documents" className="gap-1.5 text-xs sm:text-sm">
                <Printer className="h-4 w-4 shrink-0" /> Documents
              </TabsTrigger>
              <TabsTrigger value="footers" className="gap-1.5 text-xs sm:text-sm">
                <Users className="h-4 w-4 shrink-0" /> Footers
              </TabsTrigger>
              <TabsTrigger value="labels" className="gap-1.5 text-xs sm:text-sm">
                <Tag className="h-4 w-4 shrink-0" /> Labels
              </TabsTrigger>
            </TabsList>

            <TabsContent value="style" className="mt-4 space-y-4">
              <Card>
                <CardHeader>
                  <CardTitle className="text-lg">Type and colour</CardTitle>
                </CardHeader>
                <CardContent className="space-y-6">
                  <p className="text-sm text-muted-foreground">
                    Applies to printed documents. Leave these on the standard choices to keep the PDFs you have today.
                  </p>
                  <section className="space-y-3">
                    <p className="text-sm font-medium">Typeface</p>
                    <div className="grid gap-3 sm:grid-cols-2 max-w-3xl">
                      {(layoutCatalog.typefaces || []).map((opt) => (
                        <OptionCard
                          key={opt.value}
                          name="pdf-typeface"
                          value={opt.value}
                          checked={pdfLayout.typeface === opt.value}
                          onChange={() => setLayoutField('typeface', opt.value)}
                          label={opt.label}
                          description={opt.description}
                        />
                      ))}
                    </div>
                  </section>
                  <section className="space-y-3">
                    <p className="text-sm font-medium">Type size</p>
                    <div className="grid gap-3 sm:grid-cols-3 max-w-3xl">
                      {(layoutCatalog.sizes || []).map((opt) => (
                        <OptionCard
                          key={opt.value}
                          name="pdf-size"
                          value={opt.value}
                          checked={pdfLayout.size === opt.value}
                          onChange={() => setLayoutField('size', opt.value)}
                          label={opt.label}
                          description={opt.description}
                        />
                      ))}
                    </div>
                  </section>
                  <section className="space-y-3">
                    <p className="text-sm font-medium">Heading colour</p>
                    <div className="flex flex-wrap gap-2">
                      {(layoutCatalog.accents || []).map((opt) => {
                        const selected = pdfLayout.accent === opt.value;
                        return (
                          <button
                            key={opt.value}
                            type="button"
                            onClick={() => setLayoutField('accent', opt.value)}
                            className={`flex items-center gap-2 rounded-lg border px-3 py-2 text-sm ${
                              selected ? 'border-primary/50 bg-muted/40' : 'border-border hover:bg-muted/20'
                            }`}
                            aria-pressed={selected}
                          >
                            <span
                              className="h-4 w-4 rounded-full border border-border"
                              style={{ backgroundColor: opt.swatch || '#111' }}
                            />
                            {opt.label}
                          </button>
                        );
                      })}
                    </div>
                    <p className="text-xs text-muted-foreground">
                      Colours titles and rules. Body text stays black so it still prints clearly.
                    </p>
                  </section>
                </CardContent>
              </Card>

              <Card>
                <CardHeader>
                  <CardTitle className="text-lg">Paper</CardTitle>
                </CardHeader>
                <CardContent className="space-y-6">
                  <p className="text-sm text-muted-foreground">
                    Portrait documents such as bills, prescriptions, lab reports, and discharge summaries.
                    Landscape pharmacy invoices keep their own paper.
                  </p>
                  <section className="space-y-3">
                    <p className="text-sm font-medium">Size</p>
                    <div className="grid gap-3 sm:grid-cols-2 max-w-3xl">
                      {(layoutCatalog.papers || []).map((opt) => (
                        <OptionCard
                          key={opt.value}
                          name="pdf-paper"
                          value={opt.value}
                          checked={pdfLayout.paper === opt.value}
                          onChange={() => setLayoutField('paper', opt.value)}
                          label={opt.label}
                          description={opt.description}
                        />
                      ))}
                    </div>
                  </section>
                  <section className="space-y-3">
                    <p className="text-sm font-medium">Margins</p>
                    <div className="grid gap-3 sm:grid-cols-3 max-w-3xl">
                      {(layoutCatalog.margins || []).map((opt) => (
                        <OptionCard
                          key={opt.value}
                          name="pdf-margins"
                          value={opt.value}
                          checked={pdfLayout.margins === opt.value}
                          onChange={() => setLayoutField('margins', opt.value)}
                          label={opt.label}
                          description={opt.description}
                        />
                      ))}
                    </div>
                  </section>
                </CardContent>
              </Card>

              <Card>
                <CardHeader>
                  <CardTitle className="text-lg">Spacing and alignment</CardTitle>
                </CardHeader>
                <CardContent className="space-y-6">
                  <p className="text-sm text-muted-foreground">
                    Gap between blocks, padding inside tables, line spacing, and how titles and body text line up.
                    Amount columns and print position are in Alignment and position below. Letterhead space on the Letterhead tab is unchanged.
                  </p>
                  {[
                    ['spacing', 'Space between blocks', layoutCatalog.spacings],
                    ['padding', 'Padding inside tables', layoutCatalog.paddings],
                    ['line_spacing', 'Line spacing', layoutCatalog.line_spacings],
                  ].map(([field, title, options]) => (
                    <section key={field} className="space-y-3">
                      <p className="text-sm font-medium">{title}</p>
                      <div className="grid gap-3 sm:grid-cols-3 max-w-3xl">
                        {(options || []).map((opt) => (
                          <OptionCard
                            key={opt.value}
                            name={`pdf-${field}`}
                            value={opt.value}
                            checked={pdfLayout[field] === opt.value}
                            onChange={() => setLayoutField(field, opt.value)}
                            label={opt.label}
                            description={opt.description}
                          />
                        ))}
                      </div>
                    </section>
                  ))}
                  <section className="space-y-3">
                    <p className="text-sm font-medium">Title alignment</p>
                    <div className="flex flex-wrap gap-2">
                      {(layoutCatalog.aligns || []).map((opt) => {
                        const selected = pdfLayout.title_align === opt.value;
                        return (
                          <button
                            key={opt.value}
                            type="button"
                            onClick={() => setLayoutField('title_align', opt.value)}
                            className={`rounded-lg border px-3 py-2 text-sm ${
                              selected ? 'border-primary/50 bg-muted/40' : 'border-border hover:bg-muted/20'
                            }`}
                            aria-pressed={selected}
                          >
                            {opt.label}
                          </button>
                        );
                      })}
                    </div>
                  </section>
                  <section className="space-y-3">
                    <p className="text-sm font-medium">Body alignment</p>
                    <div className="flex flex-wrap gap-2">
                      {(layoutCatalog.aligns || []).map((opt) => {
                        const selected = pdfLayout.body_align === opt.value;
                        return (
                          <button
                            key={opt.value}
                            type="button"
                            onClick={() => setLayoutField('body_align', opt.value)}
                            className={`rounded-lg border px-3 py-2 text-sm ${
                              selected ? 'border-primary/50 bg-muted/40' : 'border-border hover:bg-muted/20'
                            }`}
                            aria-pressed={selected}
                          >
                            {opt.label}
                          </button>
                        );
                      })}
                    </div>
                  </section>
                </CardContent>
              </Card>

              <Card>
                <CardHeader>
                  <CardTitle className="text-lg flex flex-wrap items-center gap-2">
                    Alignment and position
                    {layoutDirty ? (
                      <span className="rounded-full border border-amber-300 bg-amber-50 px-2 py-0.5 text-xs font-normal text-amber-800">
                        Unsaved changes
                      </span>
                    ) : null}
                  </CardTitle>
                </CardHeader>
                <CardContent className="space-y-6">
                  <p className="text-sm text-muted-foreground">
                    Line amounts up in tables and move the whole print to fit your stationery or a printer that feeds off-centre.
                    The sketch updates as you change settings.
                  </p>
                  <div className="grid gap-6 lg:grid-cols-[minmax(0,1fr)_260px]">
                    <div className="space-y-6 min-w-0">
                      <section className="space-y-3">
                        <p className="text-sm font-medium">Amount and number columns</p>
                        <div className="flex flex-wrap gap-2">
                          {(layoutCatalog.number_aligns || PDF_LAYOUT_CATALOG.number_aligns).map((opt) => {
                            const selected = pdfLayout.number_align === opt.value;
                            return (
                              <button
                                key={opt.value}
                                type="button"
                                onClick={() => setLayoutField('number_align', opt.value)}
                                className={`rounded-lg border px-3 py-2 text-sm ${
                                  selected ? 'border-primary/50 bg-muted/40' : 'border-border hover:bg-muted/20'
                                }`}
                                aria-pressed={selected}
                              >
                                {opt.label}
                              </button>
                            );
                          })}
                        </div>
                        <p className="text-xs text-muted-foreground">
                          Right keeps amounts lined up on the decimal point. Applies to amount, rate, and quantity columns.
                        </p>
                      </section>

                      <section className="space-y-3">
                        <div>
                          <p className="text-sm font-medium">Print offset</p>
                          <p className="text-xs text-muted-foreground mt-0.5">
                            Shifts everything on the page. Up to {offsetLimit} mm each way, in 0.5 mm steps.
                          </p>
                        </div>
                        {[
                          ['offset_x_mm', 'Horizontal', 'Move right', 'Move left'],
                          ['offset_y_mm', 'Vertical', 'Move down', 'Move up'],
                        ].map(([key, title, plusWord, minusWord]) => {
                          const value = clampMm(pdfLayout[key], -offsetLimit, offsetLimit);
                          let meaning = 'No shift';
                          if (value > 0) meaning = `${plusWord} ${value} mm`;
                          if (value < 0) meaning = `${minusWord} ${Math.abs(value)} mm`;
                          return (
                            <div key={key} className="flex flex-wrap items-center gap-2">
                              <Label htmlFor={`pdf-${key}`} className="w-20 shrink-0 text-sm">{title}</Label>
                              <Button
                                type="button"
                                variant="outline"
                                size="sm"
                                className="h-9 w-9 p-0"
                                onClick={() => nudgeOffset(key, -0.5)}
                                disabled={value <= -offsetLimit}
                                aria-label={`${minusWord} 0.5 mm`}
                                title={`${minusWord} 0.5 mm`}
                              >
                                <Minus className="h-4 w-4" />
                              </Button>
                              <Input
                                id={`pdf-${key}`}
                                type="number"
                                step="0.5"
                                min={-offsetLimit}
                                max={offsetLimit}
                                className="w-24 h-9"
                                value={pdfLayout[key]}
                                onChange={(e) => setLayoutField(key, e.target.value)}
                                onBlur={() => commitMm(key, -offsetLimit, offsetLimit)}
                              />
                              <Button
                                type="button"
                                variant="outline"
                                size="sm"
                                className="h-9 w-9 p-0"
                                onClick={() => nudgeOffset(key, 0.5)}
                                disabled={value >= offsetLimit}
                                aria-label={`${plusWord} 0.5 mm`}
                                title={`${plusWord} 0.5 mm`}
                              >
                                <Plus className="h-4 w-4" />
                              </Button>
                              <span className="text-sm text-muted-foreground">mm</span>
                              <span className="text-xs text-muted-foreground">· {meaning}</span>
                            </div>
                          );
                        })}
                        <div className="flex flex-wrap gap-2">
                          <Button
                            type="button"
                            variant="outline"
                            size="sm"
                            onClick={() => setPdfLayout((prev) => ({ ...prev, offset_x_mm: 0, offset_y_mm: 0 }))}
                            disabled={!clampMm(pdfLayout.offset_x_mm, -offsetLimit, offsetLimit)
                              && !clampMm(pdfLayout.offset_y_mm, -offsetLimit, offsetLimit)}
                          >
                            <RotateCcw className="h-4 w-4 mr-2" />
                            Reset offset
                          </Button>
                          <Button
                            type="button"
                            variant="secondary"
                            size="sm"
                            onClick={printCalibrationPage}
                            disabled={calibrating}
                          >
                            <Crosshair className="h-4 w-4 mr-2" />
                            {calibrating ? 'Preparing…' : 'Print alignment test page'}
                          </Button>
                        </div>
                        <p className="text-xs text-muted-foreground">
                          Print the test page at actual size on your stationery, measure the corner marks with a ruler,
                          adjust the offset, and print again. It uses these settings before you save.
                        </p>
                      </section>

                      <section className="space-y-3">
                        <p className="text-sm font-medium">Top margin on page 2 onwards</p>
                        <div className="flex flex-wrap gap-2">
                          {[
                            ['auto', 'Auto'],
                            ['custom', 'Custom'],
                          ].map(([mode, label]) => {
                            const isAuto = Number(pdfLayout.continuation_top_mm) === 0 && pdfLayout.continuation_top_mm !== '';
                            const selected = mode === 'auto' ? isAuto : !isAuto;
                            return (
                              <button
                                key={mode}
                                type="button"
                                onClick={() => {
                                  if (mode === 'auto') setLayoutField('continuation_top_mm', 0);
                                  else if (isAuto) setLayoutField('continuation_top_mm', 15);
                                }}
                                className={`rounded-lg border px-3 py-2 text-sm ${
                                  selected ? 'border-primary/50 bg-muted/40' : 'border-border hover:bg-muted/20'
                                }`}
                                aria-pressed={selected}
                              >
                                {label}
                              </button>
                            );
                          })}
                        </div>
                        {Number(pdfLayout.continuation_top_mm) !== 0 || pdfLayout.continuation_top_mm === '' ? (
                          <div className="flex flex-wrap items-center gap-3 max-w-md">
                            <input
                              type="range"
                              min="1"
                              max={continuationLimit}
                              step="1"
                              className="flex-1 min-w-[10rem]"
                              value={clampMm(pdfLayout.continuation_top_mm, 0, continuationLimit)}
                              onChange={(e) => setLayoutField('continuation_top_mm', Number(e.target.value))}
                              aria-label="Page 2 top margin in mm"
                            />
                            <Input
                              type="number"
                              step="1"
                              min="0"
                              max={continuationLimit}
                              className="w-20 h-9"
                              value={pdfLayout.continuation_top_mm}
                              onChange={(e) => setLayoutField('continuation_top_mm', e.target.value)}
                              onBlur={() => commitMm('continuation_top_mm', 0, continuationLimit)}
                              aria-label="Page 2 top margin in mm"
                            />
                            <span className="text-sm text-muted-foreground">mm</span>
                          </div>
                        ) : null}
                        <p className="text-xs text-muted-foreground">
                          Auto leaves the letterhead gap on pre-printed stationery, otherwise about 10 mm.
                          Custom sets the gap above the content on every page after the first (up to {continuationLimit} mm).
                        </p>
                      </section>
                    </div>
                    <PdfLayoutDiagram
                      layout={pdfLayout}
                      includeHeader={includeHeaderOnPdfs}
                      letterheadGapMm={letterheadGapMm}
                      footerGapMm={footerGapMm}
                    />
                  </div>
                </CardContent>
              </Card>

              <Card>
                <CardHeader>
                  <CardTitle className="text-lg">Sections</CardTitle>
                </CardHeader>
                <CardContent className="space-y-6">
                  <p className="text-sm text-muted-foreground">
                    Turn printed blocks off to leave them out. Extra details stay off until you include them.
                    Line items, totals, and patient names stay on.
                  </p>
                  {(layoutCatalog.sections || []).map((group) => {
                    const printed = (group.fields || []).filter((field) => !field.optional);
                    const optional = (group.fields || []).filter((field) => field.optional);
                    const renderField = (field) => {
                      const checked = pdfLayout.sections?.[group.group]?.[field.key] === true;
                      return (
                        <label key={field.key} className="flex items-center gap-3 px-3 py-2.5 cursor-pointer">
                          <input
                            type="checkbox"
                            className="w-4 h-4 shrink-0"
                            checked={checked}
                            onChange={(e) => setLayoutSection(group.group, field.key, e.target.checked)}
                          />
                          <span className="text-sm">{field.label}</span>
                        </label>
                      );
                    };
                    return (
                      <section key={group.group} className="space-y-3">
                        <div>
                          <p className="text-sm font-medium">{group.label}</p>
                          {group.hint ? (
                            <p className="text-xs text-muted-foreground mt-0.5">{group.hint}</p>
                          ) : null}
                        </div>
                        <div className="border rounded-lg divide-y max-w-3xl">
                          {printed.map(renderField)}
                        </div>
                        {optional.length ? (
                          <div className="space-y-2 max-w-3xl">
                            <p className="text-xs font-medium text-muted-foreground">Add to the print</p>
                            <div className="border rounded-lg divide-y">
                              {optional.map(renderField)}
                            </div>
                            {group.group === 'bill' ? (
                              <p className="text-xs text-muted-foreground">
                                Aadhaar on inpatient bills still prints from the admission when the number is on file.
                                This switch adds it to OPD and lab bills.
                              </p>
                            ) : null}
                          </div>
                        ) : null}
                      </section>
                    );
                  })}
                </CardContent>
              </Card>

              <div className="flex flex-wrap gap-2">
                <Button type="button" variant="outline" size="sm" onClick={() => setPdfLayout(mergePdfLayout(null))}>
                  <RotateCcw className="h-4 w-4 mr-2" />
                  Use original style
                </Button>
                <Button type="button" variant="secondary" size="sm" onClick={() => openPreview('opd_bill', 'OPD Bill')}>
                  <Eye className="h-4 w-4 mr-2" />
                  Preview bill
                </Button>
                <Button type="button" variant="secondary" size="sm" onClick={() => openPreview('prescription', 'Prescription')}>
                  <Eye className="h-4 w-4 mr-2" />
                  Preview prescription
                </Button>
                <Button type="button" variant="secondary" size="sm" onClick={() => openPreview('lab_report', 'Lab Report')}>
                  <Eye className="h-4 w-4 mr-2" />
                  Preview lab report
                </Button>
              </div>
            </TabsContent>

            <TabsContent value="bills" className="mt-4">
              <Card>
                <CardHeader>
                  <CardTitle className="text-lg">Bill payment summary</CardTitle>
                </CardHeader>
                <CardContent className="space-y-4">
                  <label className="flex items-start gap-3 cursor-pointer">
                    <input
                      type="checkbox"
                      className="mt-1 w-4 h-4 shrink-0"
                      checked={detailedBillingOnPdfs}
                      onChange={(e) => setDetailedBillingOnPdfs(e.target.checked)}
                    />
                    <div>
                      <p className="text-sm font-medium">Detailed billing on printed bills</p>
                      <p className="text-xs text-muted-foreground mt-1">
                        When enabled, bills show net total, paid amount, and balance.
                        When disabled, only subtotal, discount, and total are shown.
                      </p>
                    </div>
                  </label>
                  <div className="grid grid-cols-1 sm:grid-cols-2 gap-4">
                    <div className="flex flex-col">
                      <p className="text-xs font-medium text-muted-foreground mb-2">Current setting</p>
                      <BillSummaryPreview detailed={detailedBillingOnPdfs} />
                    </div>
                    <div className="flex flex-col">
                      <p className="text-xs font-medium text-muted-foreground mb-2">
                        {detailedBillingOnPdfs ? 'Simple layout (when unchecked)' : 'Detailed layout (when checked)'}
                      </p>
                      <BillSummaryPreview detailed={!detailedBillingOnPdfs} />
                    </div>
                  </div>
                  <Button type="button" variant="secondary" size="sm" onClick={() => openPreview('opd_bill', 'OPD Bill')}>
                    <Eye className="h-4 w-4 mr-2" />
                    Preview full bill PDF
                  </Button>
                </CardContent>
              </Card>
            </TabsContent>

            <TabsContent value="letterhead" className="mt-4">
              <Card>
                <CardHeader>
                  <CardTitle className="text-lg">Global letterhead defaults</CardTitle>
                </CardHeader>
                <CardContent className="space-y-4">
                  <label className="flex items-start gap-3 cursor-pointer">
                    <input
                      type="checkbox"
                      className="mt-1 w-4 h-4 shrink-0"
                      checked={includeHeaderOnPdfs}
                      onChange={(e) => setIncludeHeaderOnPdfs(e.target.checked)}
                    />
                    <div>
                      <p className="text-sm font-medium">Include hospital letterhead on PDFs (default)</p>
                      <p className="text-xs text-muted-foreground mt-1">
                        Logo and hospital details from Administration → Hospital Info.
                        Individual documents can override on the Documents tab.
                      </p>
                    </div>
                  </label>
                  <div className="grid gap-4 sm:grid-cols-2 max-w-xl">
                    <div>
                      <Label htmlFor="letterhead-gap">Letterhead gap when header is off (mm)</Label>
                      <Input
                        id="letterhead-gap"
                        type="number"
                        min={0}
                        max={80}
                        step={1}
                        value={letterheadGapMm}
                        onChange={(e) => setLetterheadGapMm(e.target.value)}
                        className="mt-1"
                      />
                      <p className="text-xs text-muted-foreground mt-1">
                        Blank space at the top for pre-printed letterhead. Default 35 mm.
                      </p>
                    </div>
                    <div>
                      <Label htmlFor="footer-gap">Footer gap (mm)</Label>
                      <Input
                        id="footer-gap"
                        type="number"
                        min={0}
                        max={80}
                        step={1}
                        value={footerGapMm}
                        onChange={(e) => setFooterGapMm(e.target.value)}
                        className="mt-1"
                      />
                      <p className="text-xs text-muted-foreground mt-1">
                        Blank space at the bottom of every page for a pre-printed footer. Default 0 mm.
                      </p>
                    </div>
                  </div>
                  <Button type="button" variant="secondary" size="sm" onClick={() => openPreview('opd_bill', 'OPD Bill')}>
                    <Eye className="h-4 w-4 mr-2" />
                    Preview with these settings
                  </Button>
                </CardContent>
              </Card>
            </TabsContent>

            <TabsContent value="prescription" className="mt-4 space-y-4">
              <Card>
                <CardHeader>
                  <CardTitle className="text-lg">Prescription vitals</CardTitle>
                </CardHeader>
                <CardContent className="space-y-6">
                  <section className="space-y-3">
                    <div>
                      <p className="text-sm font-medium">Print mode</p>
                      <p className="text-xs text-muted-foreground mt-0.5">
                        Choose whether vitals are printed, left blank, or omitted.
                      </p>
                    </div>
                    <div className="grid gap-3 sm:grid-cols-3 max-w-3xl">
                      {VITALS_LAYOUT_OPTIONS.map((opt) => (
                        <OptionCard
                          key={opt.value}
                          name="prescription-vitals-layout"
                          value={opt.value}
                          checked={prescriptionVitalsLayout === opt.value}
                          onChange={() => setPrescriptionVitalsLayout(opt.value)}
                          label={opt.label}
                          description={opt.description}
                        />
                      ))}
                    </div>
                  </section>

                  {prescriptionVitalsLayout !== 'remove' ? (
                    <section className="space-y-3 border-t pt-6">
                      <div>
                        <p className="text-sm font-medium">Placement on prescription</p>
                        <p className="text-xs text-muted-foreground mt-0.5">
                          Where the vitals block sits relative to medicines.
                        </p>
                      </div>
                      <div className="grid gap-3 sm:grid-cols-3 max-w-3xl">
                        {VITALS_POSITION_OPTIONS.map((opt) => (
                          <OptionCard
                            key={opt.value}
                            name="prescription-vitals-position"
                            value={opt.value}
                            checked={prescriptionVitalsPosition === opt.value}
                            onChange={() => setPrescriptionVitalsPosition(opt.value)}
                            label={opt.label}
                            description={opt.description}
                            leading={<VitalsPlacementSketch position={opt.value} />}
                          />
                        ))}
                      </div>
                      {prescriptionVitalsPosition !== 'top' ? (
                        <div className="max-w-3xl grid gap-3 sm:grid-cols-3">
                          <div className="sm:col-span-1">
                            <Label htmlFor="vitals-column-width">
                              {prescriptionVitalsLayout === 'blank'
                                ? 'Blank column width'
                                : 'Column width'}
                              {' '}(inches)
                            </Label>
                            <Input
                              id="vitals-column-width"
                              type="number"
                              min={prescriptionVitalsColumnWidthMinIn}
                              max={prescriptionVitalsColumnWidthMaxIn}
                              step={0.05}
                              value={prescriptionVitalsColumnWidthIn}
                              onChange={(e) => setPrescriptionVitalsColumnWidthIn(e.target.value)}
                              className="mt-1"
                            />
                            <p className="text-xs text-muted-foreground mt-1">
                              {prescriptionVitalsColumnWidthMinIn}&quot; – {prescriptionVitalsColumnWidthMaxIn}&quot;. Default 1.75&quot;.
                            </p>
                          </div>
                        </div>
                      ) : null}
                    </section>
                  ) : null}

                  <section className="space-y-3 border-t pt-6">
                    <div>
                      <p className="text-sm font-medium">Vitals to collect &amp; display</p>
                      <p className="text-xs text-muted-foreground mt-0.5">
                        Reception and nurses only see these fields when recording vitals.
                      </p>
                    </div>
                    <div className="border rounded-lg divide-y max-w-3xl">
                      {[...selectedRows, ...unselectedRows].map((item) => {
                        const selected = prescriptionVitalFields.includes(item.key);
                        const orderIdx = prescriptionVitalFields.indexOf(item.key);
                        return (
                          <div key={item.key} className="flex items-center gap-3 px-3 py-2.5">
                            <input
                              type="checkbox"
                              className="w-4 h-4 shrink-0"
                              checked={selected}
                              onChange={() => toggleVitalField(item.key)}
                              aria-label={`Show ${item.label}`}
                            />
                            <div className="flex-1 min-w-0">
                              <p className="text-sm font-medium">{item.label}</p>
                              {item.unit ? <p className="text-xs text-muted-foreground">{item.unit}</p> : null}
                            </div>
                            {selected ? (
                              <div className="flex items-center gap-1 shrink-0">
                                <span className="text-xs text-muted-foreground w-5 text-right">{orderIdx + 1}</span>
                                <Button type="button" variant="ghost" size="sm" className="h-7 w-7 p-0"
                                  disabled={orderIdx <= 0} onClick={() => moveVitalField(item.key, -1)}
                                  aria-label={`Move ${item.label} up`}>
                                  <ChevronUp className="h-4 w-4" />
                                </Button>
                                <Button type="button" variant="ghost" size="sm" className="h-7 w-7 p-0"
                                  disabled={orderIdx >= prescriptionVitalFields.length - 1}
                                  onClick={() => moveVitalField(item.key, 1)}
                                  aria-label={`Move ${item.label} down`}>
                                  <ChevronDown className="h-4 w-4" />
                                </Button>
                              </div>
                            ) : null}
                          </div>
                        );
                      })}
                    </div>
                  </section>

                  <Button type="button" variant="secondary" size="sm" onClick={() => openPreview('prescription', 'Prescription')}>
                    <Eye className="h-4 w-4 mr-2" />
                    Preview prescription PDF
                  </Button>
                </CardContent>
              </Card>

              {blankRxFormats.length > 0 ? (
                <BlankRxFormatsCard
                  formats={blankRxFormats}
                  sections={blankRxSections}
                  max={blankRxFormatsMax}
                  vitalsAreaRemoved={prescriptionVitalsLayout === 'remove'}
                  onChange={setBlankRxFormats}
                  onPreview={(format) => openPreview(
                    'prescription', `Blank Rx: ${format.name || 'New format'}`, format.sections,
                  )}
                />
              ) : null}
            </TabsContent>

            <TabsContent value="documents" className="mt-4">
              <Card>
                <CardHeader>
                  <CardTitle className="text-lg">Per-document letterhead</CardTitle>
                </CardHeader>
                <CardContent className="space-y-4">
                  <p className="text-sm text-muted-foreground">
                    Override letterhead per document type. Lab report settings apply to single, package, and combined prints.
                  </p>
                  <DocumentOverrideTable
                    groups={groupedCatalog}
                    overrides={overrides}
                    onChange={setOverride}
                    namePrefix="override"
                    onPreview={openPreview}
                  />
                </CardContent>
              </Card>
            </TabsContent>

            <TabsContent value="footers" className="mt-4">
              <Card>
                <CardHeader>
                  <CardTitle className="text-lg">Staff footers (reception &amp; lab)</CardTitle>
                </CardHeader>
                <CardContent className="space-y-4">
                  <label className="flex items-start gap-3 cursor-pointer">
                    <input
                      type="checkbox"
                      className="mt-1 w-4 h-4 shrink-0"
                      checked={includeFooterOnPdfs}
                      onChange={(e) => setIncludeFooterOnPdfs(e.target.checked)}
                    />
                    <div>
                      <p className="text-sm font-medium">Show staff names on PDF footers (default)</p>
                      <p className="text-xs text-muted-foreground mt-1">
                        Bills show Prepared by / Printed by. Lab reports show technician and pathologist blocks.
                      </p>
                    </div>
                  </label>
                  <DocumentOverrideTable
                    groups={groupedFooterCatalog}
                    overrides={footerOverrides}
                    onChange={setFooterOverride}
                    namePrefix="footer-override"
                    onPreview={openPreview}
                  />
                </CardContent>
              </Card>
            </TabsContent>

            <TabsContent value="labels" className="mt-4 space-y-4">
              <Card>
                <CardHeader>
                  <CardTitle className="text-lg">Label sizes</CardTitle>
                </CardHeader>
                <CardContent className="space-y-3">
                  <p className="text-sm text-muted-foreground">
                    Each label keeps its own sticker size, DPI, and layout. Saving writes to this
                    hospital, so every computer on the network prints that size.
                  </p>
                </CardContent>
              </Card>
              {LABEL_SIZE_SECTIONS.map((section) => (
                <div key={section.key} className="space-y-2">
                  <LabelSettingsFields
                    title={section.title}
                    settings={labelSettings[section.key]}
                    onChange={(next) => setLabelSettings((prev) => ({ ...prev, [section.key]: next }))}
                    showLabName={!!section.showLabName}
                  />
                  <p className="text-xs text-muted-foreground px-1">{section.hint}</p>
                  <div className="flex justify-end">
                    <Button
                      type="button"
                      variant="secondary"
                      size="sm"
                      disabled={saving || savingLabelKey === section.key}
                      onClick={() => saveOneLabel(section)}
                    >
                      <Save className="h-4 w-4 mr-2" />
                      {savingLabelKey === section.key ? 'Saving…' : `Save ${section.title} size`}
                    </Button>
                  </div>
                </div>
              ))}
            </TabsContent>
          </Tabs>

          <Button onClick={handleSave} disabled={saving}>
            <Save className="h-4 w-4 mr-2" />
            {saving ? 'Saving…' : 'Save customisations'}
          </Button>
        </>
      )}

      <PrintSettingsPreviewDialog
        open={previewOpen}
        onClose={() => setPreviewOpen(false)}
        reportType={previewReport.key}
        reportLabel={previewReport.label}
        blankRxSections={previewReport.blankRx || null}
        draftSettings={draftSettings}
      />
    </div>
  );
};

export default PrintSettingsPage;
