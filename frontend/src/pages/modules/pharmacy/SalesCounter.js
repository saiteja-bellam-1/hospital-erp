import React, { useState, useCallback, useEffect, useMemo, useRef } from 'react';
import axios from 'axios';
import { useNavigate, useParams, useLocation } from 'react-router-dom';
import { Card, CardContent, CardHeader, CardTitle } from '../../../components/ui/card';
import { Button } from '../../../components/ui/button';
import { Input } from '../../../components/ui/input';
import { Label } from '../../../components/ui/label';
import { Textarea } from '../../../components/ui/textarea';
import { Select, SelectContent, SelectItem, SelectTrigger, SelectValue } from '../../../components/ui/select';
import { Badge } from '../../../components/ui/badge';
import { Dialog, DialogContent, DialogFooter, DialogHeader, DialogTitle } from '../../../components/ui/dialog';
import { useToast } from '../../../hooks/use-toast';
import { ToastAction } from '../../../components/ui/toast';
import { Search, Trash2, Receipt, Printer, Plus, ChevronDown, ChevronUp, User, Pencil } from 'lucide-react';
import { errMsg } from '../PharmacyModule';
import PdfPreviewDialog from '../../../components/PdfPreviewDialog';
import PatientSearchPicker from '../../../components/PatientSearchPicker';
import QuickMedicineDialog from '../../../components/pharmacy/QuickMedicineDialog';
import PharmacyBatchSelectDialog from '../../../components/pharmacy/PharmacyBatchSelectDialog';
import {
  calcLineSubtotal,
  combinedBaseQty,
  displayPharmacyNumericInput,
  formatBatchSummary,
  formatRatesHint,
  lineGrossBeforeDiscount,
  linePricingSource,
  lineCatalogStripRate,
  lineOverrideStripRate,
  normalizeTabQtyToStrips,
  tabEntryToStrips,
  pharmacyNoSpinInputClass,
  stripSaleRate,
  supportsStripSale,
  tabSaleRate,
  roundMoney,
} from '../../../utils/pharmacyUnits';
import { computeLineTax, hsnTotalTaxPct } from '../../../utils/pharmacyHsnTax';
import PharmacyStoreSelector from '../../../components/pharmacy/PharmacyStoreSelector';
import { usePharmacyStore } from '../../../contexts/PharmacyStoreContext';
import { usePharmacyPermissions } from '../../../hooks/usePharmacyPermissions';
import FormNavContainer from '../../../components/FormNavContainer';
import { NAV_SKIP_ATTR, navCellProps } from '../../../utils/formNavigation';
import { groupSaleItemsForCart, lineHasStockIssue, lineEditStoreStock } from './saleEditUtils';
import { useAuth } from '../../../contexts/AuthContext';
import { userRoleList } from '../../../components/admin/AdminOverride';
import SaleRateOverrideDialog, { RATE_ADJUST_ROLES, RATE_OVERRIDE_RESET } from '../../../components/pharmacy/SaleRateOverrideDialog';

function medicineNeedsDoctor(medicine) {
  if (!medicine) return false;
  return !!(
    medicine.is_schedule_h
    || medicine.is_schedule_h1
    || medicine.is_narcotic
    || medicine.is_tramadol
    || medicine.is_controlled
  );
}

const BARCODE_DIGIT_MIN = 12;

function barcodeDigitCount(value) {
  return (value || '').replace(/\D/g, '').length;
}

function isLikelyFullBarcode(value) {
  return barcodeDigitCount(value) >= BARCODE_DIGIT_MIN;
}

const CART_KEY = 'pharmacy_pos_cart_v1';

function loadCart() {
  try {
    const raw = sessionStorage.getItem(CART_KEY);
    return raw ? JSON.parse(raw) : null;
  } catch {
    return null;
  }
}

function saveCart(storeId, items, customer, prescription) {
  try {
    sessionStorage.setItem(CART_KEY, JSON.stringify({ storeId, items, customer, prescription }));
  } catch { /* ignore quota */ }
}

function clearCartStorage() {
  sessionStorage.removeItem(CART_KEY);
}

function admissionMatchesTerm(patient, term) {
  const q = String(term || '').trim().toLowerCase();
  if (!q) return false;
  const number = String(patient?.admission_number || '').toLowerCase();
  const id = patient?.admission_id != null ? String(patient.admission_id) : '';
  return (number && number.includes(q)) || (id && id === q);
}

function admissionExactMatch(patient, term) {
  const q = String(term || '').trim().toLowerCase();
  const number = String(patient?.admission_number || '').toLowerCase();
  const id = patient?.admission_id != null ? String(patient.admission_id) : '';
  return (number && number === q) || (id && id === q);
}

function patientFromRx(rx) {
  const name = (rx?.patient_name || '').trim();
  const parts = name.split(/\s+/).filter(Boolean);
  if (!rx?.patient_id && !name) return null;
  return {
    patient_id: rx.patient_id || '',
    first_name: parts[0] || name,
    last_name: parts.slice(1).join(' '),
    primary_phone: '',
    address: '',
  };
}

export default function SalesCounter() {
  const { toast } = useToast();
  const navigate = useNavigate();
  const location = useLocation();
  const { saleId } = useParams();
  const isEditing = Boolean(saleId);
  const { activeStoreId, activeStore, storeLocked } = usePharmacyStore();
  const { hasPerm } = usePharmacyPermissions();
  const { user } = useAuth();
  // Per-sale rate override: any seller may request one; pharmacy_admin /
  // hospital_admin / super_admin apply it directly, everyone else needs an
  // admin to approve it on the spot (username + password in the dialog).
  const isRateAdmin = useMemo(
    () => userRoleList(user).some((r) => RATE_ADJUST_ROLES.includes(r)),
    [user],
  );
  const [rateEditIndex, setRateEditIndex] = useState(null);

  const [customer, setCustomer] = useState({
    patient_phone: '', patient_ip_id: '', patient_name: '', patient_address: '',
    doctor_number: '', doctor_name: '', payment_type: 'cash',
  });
  const [billingMode, setBillingMode] = useState('cash_at_pharmacy');
  const [patientAdmissionNumber, setPatientAdmissionNumber] = useState('');
  const [admissionDraft, setAdmissionDraft] = useState('');
  const [admissionMatches, setAdmissionMatches] = useState([]);
  const [admissionSearching, setAdmissionSearching] = useState(false);
  const [admissionMiss, setAdmissionMiss] = useState(false);
  const admissionFocusedRef = useRef(false);
  const admissionLockRef = useRef(false);
  const admissionSearchSeq = useRef(0);
  const admissionTimer = useRef(null);
  const [taxMode, setTaxMode] = useState('inclusive');
  const [hsnList, setHsnList] = useState([]);
  const [items, setItems] = useState([]);
  const [lookupQ, setLookupQ] = useState('');
  const [lookupResults, setLookupResults] = useState([]);
  const [searching, setSearching] = useState(false);
  const [submitting, setSubmitting] = useState(false);
  const [lastSale, setLastSale] = useState(null);
  const [previewSaleId, setPreviewSaleId] = useState(null);
  const [selectedPatient, setSelectedPatient] = useState(null);
  const [medicineDialogOpen, setMedicineDialogOpen] = useState(false);
  const [medicinePrefill, setMedicinePrefill] = useState({});
  const [cartRestored, setCartRestored] = useState(false);
  const [patientPanelOpen, setPatientPanelOpen] = useState(false);
  const [batchPick, setBatchPick] = useState(null);
  const [billDiscountAmount, setBillDiscountAmount] = useState('');
  // Counter collection: blank = full (cash) / nothing (credit); a figure in
  // between records a part payment and leaves the balance on credit.
  const [amountReceived, setAmountReceived] = useState('');
  const [tenderMethod, setTenderMethod] = useState('cash');
  const [editingSale, setEditingSale] = useState(null);
  const [editReason, setEditReason] = useState('');
  const [editReasonOpen, setEditReasonOpen] = useState(false);
  const [loadingEdit, setLoadingEdit] = useState(isEditing);
  const [patientPrescriptions, setPatientPrescriptions] = useState([]);
  const [activePrescription, setActivePrescription] = useState(null);
  const [loadingPrescription, setLoadingPrescription] = useState(false);
  const [posSettings, setPosSettings] = useState({
    use_default_rate_tiers: false,
    default_rate_tier_cash: 'A',
    default_rate_tier_credit: 'A',
    default_tax_mode_sales: 'inclusive',
  });
  // Set when Dispense opens this counter with a specific Rx, so patient
  // search does not replace that cart with a different prescription.
  const explicitRxRef = useRef(null);
  const explicitStoreRef = useRef(null);
  const loadedDispenseKey = useRef('');

  const counterStoreId = editingSale?.store_id || activeStoreId;
  const canSelectRateTier = hasPerm('select_rate_tier');
  const useDefaultRates = !!posSettings.use_default_rate_tiers;
  // Ask for Rate A/B after batch pick only when defaults are off and user may pick tiers.
  const askRateOnBatchPick = canSelectRateTier && !useDefaultRates;
  const defaultSalesTaxMode = posSettings.default_tax_mode_sales === 'exclusive'
    ? 'exclusive'
    : 'inclusive';

  const defaultTierFor = useCallback((paymentType) => {
    if (!posSettings.use_default_rate_tiers) return 'A';
    const key = paymentType === 'credit' ? 'default_rate_tier_credit' : 'default_rate_tier_cash';
    const tier = (posSettings[key] || 'A').toUpperCase();
    return tier === 'B' ? 'B' : 'A';
  }, [posSettings]);

  useEffect(() => {
    axios.get('/api/pharmacy/hsn').then((r) => setHsnList(r.data || [])).catch(() => {});
  }, []);

  useEffect(() => {
    axios.get('/api/pharmacy/pos-settings')
      .then((r) => {
        const d = r.data || {};
        const salesTax = d.default_tax_mode_sales === 'exclusive' ? 'exclusive' : 'inclusive';
        setPosSettings({
          use_default_rate_tiers: !!d.use_default_rate_tiers,
          default_rate_tier_cash: d.default_rate_tier_cash === 'B' ? 'B' : 'A',
          default_rate_tier_credit: d.default_rate_tier_credit === 'B' ? 'B' : 'A',
          default_tax_mode_sales: salesTax,
        });
        // Apply to new bills only — edit mode loads tax_mode from the sale.
        if (!isEditing) setTaxMode(salesTax);
      })
      .catch(() => {});
  }, [isEditing]);

  useEffect(() => {
    if (isEditing || cartRestored || !activeStoreId) return;
    if (location.state?.dispenseRx || explicitRxRef.current) return;
    const saved = loadCart();
    let cancelled = false;
    (async () => {
      if (saved && saved.storeId === activeStoreId && Array.isArray(saved.items)) {
        const refreshed = await Promise.all((saved.items || []).map(async (ln) => {
          const batches = await loadBatchesForMedicine(ln.medicine?.id);
          const autoBatch = Boolean(ln.auto_batch) || !ln.batch_id;
          const preview = batches[0] || ln.batch || null;
          const batch = ln.batch_id
            ? (batches.find((b) => b.id === ln.batch_id) || ln.batch || null)
            : (autoBatch ? preview : (ln.batch || preview));
          return {
            ...ln,
            batches,
            batch,
            batch_id: autoBatch ? null : (batch?.id || null),
            auto_batch: autoBatch,
            batch_number: batch?.batch_number || ln.batch_number || null,
          };
        }));
        if (!cancelled) {
          setItems(refreshed);
          if (saved.customer) setCustomer(saved.customer);
          if (saved.prescription) setActivePrescription(saved.prescription);
        }
      }
      if (!cancelled) setCartRestored(true);
    })();
    return () => { cancelled = true; };
  // loadBatchesForMedicine closes over activeStoreId; restore runs once per store.
  // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [activeStoreId, cartRestored, isEditing, location.state]);

  useEffect(() => {
    if (!saleId) return;
    let cancelled = false;
    (async () => {
      setLoadingEdit(true);
      try {
        const r = await axios.get(`/api/pharmacy/sales/${saleId}`);
        const sale = r.data || {};
        if (cancelled) return;
        setEditingSale({
          id: sale.id,
          sale_number: sale.sale_number,
          store_id: sale.store_id,
          admission_number: sale.admission_number || '',
        });
        setCustomer({
          patient_phone: sale.patient_phone || '',
          patient_ip_id: sale.patient_ip_id || '',
          patient_name: sale.patient_name || '',
          patient_address: sale.patient_address || '',
          doctor_number: sale.doctor_number || '',
          doctor_name: sale.doctor_name || '',
          payment_type: sale.payment_type || 'cash',
        });
        setBillingMode(sale.billing_mode || 'cash_at_pharmacy');
        setTaxMode(sale.tax_mode || 'inclusive');
        setBillDiscountAmount(
          sale.bill_discount_amount != null && Number(sale.bill_discount_amount) > 0
            ? String(sale.bill_discount_amount)
            : '',
        );
        if (sale.patient_ip_id) {
          const parts = (sale.patient_name || '').trim().split(/\s+/);
          setSelectedPatient({
            patient_id: sale.patient_ip_id,
            first_name: parts[0] || '',
            last_name: parts.slice(1).join(' '),
            primary_phone: sale.patient_phone || '',
            address: sale.patient_address || '',
          });
          setPatientPanelOpen(true);
        } else {
          setSelectedPatient(null);
        }
        const grouped = groupSaleItemsForCart(sale.items || []);
        const storeId = sale.store_id;
        const cartLines = await Promise.all(grouped.map(async (ln) => {
          const medR = await axios.get(`/api/pharmacy/medicines/${ln.medicine_id}`);
          const medicine = medR.data;
          let batches = [];
          if (storeId) {
            try {
              const bR = await axios.get('/api/pharmacy/inventory/batches', {
                params: {
                  medicine_id: ln.medicine_id,
                  store_id: storeId,
                  active_only: false,
                  ...(ln.batch_id ? { include_batch_id: ln.batch_id } : {}),
                },
              });
              batches = bR.data || [];
            } catch { /* ignore */ }
          }
          const batch = ln.batch_id
            ? (batches.find((b) => b.id === ln.batch_id) || {
              id: ln.batch_id,
              batch_number: ln.batch_number || `Batch #${ln.batch_id}`,
            })
            : (batches[0] || (ln.batch_number ? { batch_number: ln.batch_number } : null));
          if (batch && batch.id && !batches.some((b) => b.id === batch.id)) {
            batches = [batch, ...batches];
          }
          const autoBatch = !ln.batch_id;
          const tempLine = {
            medicine,
            batch,
            batch_id: autoBatch ? null : (batch?.id || null),
            rate_tier: ln.rate_tier || 'A',
          };
          const original_need_qty = combinedBaseQty(
            ln.qty_tabs,
            ln.qty_strips,
            linePricingSource(tempLine),
          );
          return {
            medicine,
            qty_tabs: ln.qty_tabs,
            qty_strips: ln.qty_strips || '',
            rate_tier: ln.rate_tier || 'A',
            discount_pct: ln.discount_pct ?? '',
            batch_id: autoBatch ? null : (batch?.id || null),
            batch,
            batches,
            auto_batch: autoBatch,
            original_batch_id: ln.original_batch_id ?? batch?.id ?? null,
            original_batch_qty: ln.original_batch_qty || 0,
            batch_number: ln.batch_number || batch?.batch_number || null,
            original_need_qty,
            barcode_scanned: ln.barcode_scanned,
            override_strip_rate: ln.override_strip_rate ?? null,
            rate_override_reason: ln.rate_override_reason || '',
            // Saved override: re-sending it unchanged needs no new approval.
            stored_override_strip_rate: ln.override_strip_rate ?? null,
            stored_override_approved_by: ln.rate_overridden_by_name || null,
            rate_override_approved_by: ln.rate_overridden_by_name || null,
          };
        }));
        if (!cancelled) {
          setItems(cartLines);
          setCartRestored(true);
        }
      } catch (e) {
        if (!cancelled) {
          toast({ variant: 'destructive', title: 'Failed to load sale', description: errMsg(e) });
          navigate('/dashboard/pharmacy/sales');
        }
      } finally {
        if (!cancelled) setLoadingEdit(false);
      }
    })();
    return () => { cancelled = true; };
  }, [saleId, navigate, toast]);

  useEffect(() => {
    if (isEditing || !cartRestored || !activeStoreId) return;
    saveCart(activeStoreId, items, customer, activePrescription);
  }, [items, customer, activePrescription, activeStoreId, cartRestored, isEditing]);

  const lookup = useCallback(async (q) => {
    if (!q || q.length < 2) { setLookupResults([]); return; }
    if (!counterStoreId) { setLookupResults([]); return; }
    setSearching(true);
    try {
      const trimmed = q.trim();
      const params = { store_id: counterStoreId };
      if (isLikelyFullBarcode(trimmed)) {
        params.barcode = trimmed;
        params.q = trimmed;
      } else {
        params.q = trimmed;
      }
      const medReq = axios.get('/api/pharmacy/medicines/lookup', { params }).catch(() => ({ data: [] }));
      const pkgReq = isLikelyFullBarcode(trimmed)
        ? Promise.resolve({ data: [] })
        : axios.get('/api/pharmacy/packages/lookup', {
          params: { q: trimmed, store_id: counterStoreId, limit: 8 },
        }).catch(() => ({ data: [] }));
      const [medR, pkgR] = await Promise.all([medReq, pkgReq]);
      const medicines = (medR.data || []).map((m) => ({ ...m, kind: 'medicine' }));
      const packages = (pkgR.data || []).map((p) => ({ ...p, kind: 'package' }));
      setLookupResults([...packages, ...medicines]);
    } catch { setLookupResults([]); }
    finally { setSearching(false); }
  }, [counterStoreId]);

  const onLookupChange = (v) => { setLookupQ(v); lookup(v); };

  const openMedicineCreate = () => {
    setMedicinePrefill({ name: lookupQ.trim(), medicine_code: lookupQ.trim() });
    setMedicineDialogOpen(true);
  };

  const handleMedicineCreated = async (med) => {
    try {
      const r = await axios.get('/api/pharmacy/medicines/lookup', {
        params: { q: med.name, store_id: counterStoreId },
      });
      const match = (r.data || []).find((m) => m.id === med.id) || med;
      addLine(match);
    } catch {
      addLine(med);
    }
    setLookupQ('');
    setLookupResults([]);
  };

  useEffect(() => {
    if (selectedPatient) setPatientPanelOpen(true);
  }, [selectedPatient]);

  useEffect(() => {
    const patientUuid = selectedPatient?.patient_id;
    if (!patientUuid) {
      setPatientAdmissionNumber('');
      return undefined;
    }
    let cancelled = false;
    axios.get(`/api/pharmacy/patients/${patientUuid}/active-admission`)
      .then((r) => {
        if (cancelled) return;
        const num = r.data?.admission_number || '';
        // A lookup just applied a specific stay. Keep that number if this
        // patient is not currently admitted; otherwise show the active stay.
        if (admissionLockRef.current && admissionLockRef.current === patientUuid) {
          admissionLockRef.current = null;
          if (num) {
            setPatientAdmissionNumber(num);
            setAdmissionDraft(num);
          }
          return;
        }
        admissionLockRef.current = null;
        setPatientAdmissionNumber(num);
      })
      .catch(() => {
        if (!cancelled) {
          admissionLockRef.current = null;
          setPatientAdmissionNumber('');
        }
      });
    return () => { cancelled = true; };
  }, [selectedPatient?.patient_id]);

  useEffect(() => {
    if (isEditing || admissionFocusedRef.current) return;
    setAdmissionDraft(patientAdmissionNumber || activePrescription?.admission_number || '');
  }, [patientAdmissionNumber, activePrescription?.admission_number, isEditing]);

  useEffect(() => {
    if (!isEditing) return;
    setAdmissionDraft(editingSale?.admission_number || '');
  }, [isEditing, editingSale?.admission_number]);

  const handlePatientChange = (patient) => {
    explicitRxRef.current = null;
    explicitStoreRef.current = null;
    setSelectedPatient(patient);
    setPatientPrescriptions([]);
    setActivePrescription(null);
    if (!patient) {
      setCustomer({
        patient_phone: '', patient_ip_id: '', patient_name: '', patient_address: '',
        doctor_number: '', doctor_name: '', payment_type: customer.payment_type,
      });
      setBillingMode('cash_at_pharmacy');
      setAdmissionMatches([]);
      setAdmissionMiss(false);
      if (!admissionFocusedRef.current) setAdmissionDraft('');
      return;
    }
    const name = [patient.first_name, patient.last_name].filter(Boolean).join(' ').trim();
    setCustomer((s) => ({
      ...s,
      patient_phone: patient.primary_phone || '',
      patient_ip_id: patient.patient_id || '',
      patient_name: name,
      patient_address: patient.address || patient.village || '',
    }));
  };

  const applyAdmissionPatient = (patient) => {
    if (!patient) return;
    if (admissionTimer.current) clearTimeout(admissionTimer.current);
    admissionSearchSeq.current += 1;
    admissionLockRef.current = patient.patient_id || true;
    const number = patient.admission_number || '';
    setAdmissionDraft(number);
    setPatientAdmissionNumber(number);
    setAdmissionMatches([]);
    setAdmissionMiss(false);
    setAdmissionSearching(false);
    if (patient.admission_status === 'admitted') setBillingMode('inpatient_bill');
    handlePatientChange(patient);
  };

  const runAdmissionSearch = async (term, { pickSingle = false } = {}) => {
    const q = String(term || '').trim();
    const seq = ++admissionSearchSeq.current;
    if (!q) {
      setAdmissionMatches([]);
      setAdmissionMiss(false);
      setAdmissionSearching(false);
      return;
    }
    setAdmissionSearching(true);
    setAdmissionMiss(false);
    try {
      const res = await axios.post('/api/patients/search', {
        search_term: q,
        sort_by: 'name',
        sort_order: 'asc',
        include_admissions: true,
      });
      if (seq !== admissionSearchSeq.current) return;
      const hits = (res.data?.patients || []).filter((p) => admissionMatchesTerm(p, q)).slice(0, 8);
      const exact = hits.filter((p) => admissionExactMatch(p, q));
      if (exact.length === 1 || (pickSingle && hits.length === 1)) {
        applyAdmissionPatient(exact[0] || hits[0]);
        return;
      }
      setAdmissionMatches(hits);
      setAdmissionMiss(hits.length === 0 && q.length >= 3);
    } catch {
      if (seq !== admissionSearchSeq.current) return;
      setAdmissionMatches([]);
      setAdmissionMiss(true);
    } finally {
      if (seq === admissionSearchSeq.current) setAdmissionSearching(false);
    }
  };

  const onAdmissionInput = (value) => {
    admissionFocusedRef.current = true;
    setAdmissionDraft(value);
    setAdmissionMiss(false);
    if (admissionTimer.current) clearTimeout(admissionTimer.current);
    const q = value.trim();
    if (!q) {
      admissionSearchSeq.current += 1;
      setAdmissionMatches([]);
      setAdmissionSearching(false);
      return;
    }
    admissionTimer.current = setTimeout(() => {
      runAdmissionSearch(q);
    }, 300);
  };

  const loadBatchesForMedicine = async (medicineId, { forLine } = {}) => {
    if (!medicineId || !counterStoreId) return [];
    try {
      const r = await axios.get('/api/pharmacy/inventory/batches', {
        params: {
          medicine_id: medicineId,
          store_id: counterStoreId,
          active_only: !isEditing,
          ...(forLine?.batch_id ? { include_batch_id: forLine.batch_id } : {}),
        },
      });
      let batches = r.data || [];
      if (!isEditing) {
        batches = batches.filter((b) => (b.quantity_in_stock || 0) > 0);
      }
      if (forLine?.batch_id) {
        const found = batches.some((b) => b.id === forLine.batch_id);
        if (!found && forLine.batch) {
          batches = [forLine.batch, ...batches];
        }
      }
      return batches;
    } catch {
      return forLine?.batch ? [forLine.batch] : [];
    }
  };

  const loadPrescriptionIntoPos = async (rx) => {
    if (!rx) return;
    explicitRxRef.current = rx.id;
    explicitStoreRef.current = counterStoreId;
    setLoadingPrescription(true);
    try {
      const cartLines = await Promise.all((rx.items || [])
        .filter((item) => Number(item.quantity_remaining || 0) > 0 && item.medicine_id)
        .map(async (item) => {
          let medicine = {
            id: item.medicine_id,
            name: item.medicine_name || `Medicine #${item.medicine_id}`,
            medicine_code: item.is_unmapped ? 'UNMAPPED' : '',
            strip_conversion_factor: item.strip_conversion_factor || 1,
          };
          try {
            const medR = await axios.get(`/api/pharmacy/medicines/${item.medicine_id}`);
            medicine = medR.data || medicine;
          } catch { /* keep the line so the pharmacist can still see it */ }
          const batches = await loadBatchesForMedicine(item.medicine_id);
          const nearest = batches[0] || null;
          return {
            medicine,
            prescription_item_id: item.item_id,
            qty_tabs: item.quantity_remaining,
            qty_strips: '',
            rate_tier: defaultTierFor(customer.payment_type),
            discount_pct: medicine.item_discount_pct || medicine.default_discount_pct || '',
            batch_id: null,
            batch: nearest,
            batches,
            auto_batch: true,
            batch_number: nearest?.batch_number || null,
            barcode_scanned: false,
          };
        }));
      setItems(cartLines);
      setActivePrescription(rx);
      setBillingMode(rx.admission_id ? 'inpatient_bill' : 'cash_at_pharmacy');
      setCustomer((s) => ({
        ...s,
        patient_ip_id: rx.patient_id || s.patient_ip_id,
        patient_name: (rx.patient_name || '').trim() || s.patient_name,
        doctor_name: rx.doctor_name || s.doctor_name,
      }));
      toast({
        title: `Prescription ${rx.prescription_number} loaded`,
        description: cartLines.length
          ? `${cartLines.length} item(s) in the cart. Choose a batch, qty, and rate, then save.`
          : 'Nothing left to dispense on this prescription.',
      });
    } catch (e) {
      setActivePrescription(null);
      toast({ variant: 'destructive', title: 'Could not load prescription', description: errMsg(e) });
    } finally {
      setLoadingPrescription(false);
    }
  };

  useEffect(() => {
    if (isEditing || !selectedPatient?.patient_id || !counterStoreId) return;
    let cancelled = false;
    let handedOff = false;
    const keepLoadedRx = explicitRxRef.current && explicitStoreRef.current === counterStoreId;
    if (!keepLoadedRx) setLoadingPrescription(true);
    axios.get('/api/pharmacy/prescriptions/pending', {
      params: { patient_id: selectedPatient.patient_id },
    }).then(async (r) => {
      if (cancelled) return;
      const all = r.data || [];
      const outpatientRows = all.filter((rx) => !rx.admission_id);
      setPatientPrescriptions(outpatientRows);
      if (keepLoadedRx) return;
      if (explicitRxRef.current) {
        const match = all.find((rx) => rx.id === explicitRxRef.current);
        if (match) {
          handedOff = true;
          await loadPrescriptionIntoPos(match);
          return;
        }
      }
      if (outpatientRows.length > 0) {
        handedOff = true;
        await loadPrescriptionIntoPos(outpatientRows[0]);
      } else if (!explicitRxRef.current) {
        setActivePrescription(null);
      }
    }).catch(() => {
      if (!cancelled) {
        setPatientPrescriptions([]);
        if (!explicitRxRef.current) setActivePrescription(null);
      }
    }).finally(() => {
      if (!cancelled && !handedOff && !keepLoadedRx) setLoadingPrescription(false);
    });
    return () => { cancelled = true; };
  // The loader intentionally runs when patient/store selection changes.
  // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [isEditing, selectedPatient?.patient_id, counterStoreId]);

  useEffect(() => {
    const rx = location.state?.dispenseRx;
    if (isEditing || !rx || !counterStoreId) return;
    const key = `${rx.id}:${counterStoreId}`;
    if (loadedDispenseKey.current === key) return;
    let cancelled = false;
    explicitRxRef.current = rx.id;
    explicitStoreRef.current = counterStoreId;
    const patient = patientFromRx(rx);
    if (patient?.patient_id) {
      setSelectedPatient(patient);
      setPatientPanelOpen(true);
    }
    setCustomer((s) => ({
      ...s,
      patient_ip_id: rx.patient_id || '',
      patient_name: (rx.patient_name || '').trim(),
      doctor_name: rx.doctor_name || s.doctor_name,
    }));
    setBillingMode(rx.admission_id ? 'inpatient_bill' : 'cash_at_pharmacy');
    (async () => {
      await loadPrescriptionIntoPos(rx);
      if (cancelled) return;
      loadedDispenseKey.current = key;
      setCartRestored(true);
      navigate('/dashboard/pharmacy/sales-counter', { replace: true, state: null });
    })();
    return () => { cancelled = true; };
  // Load once per Rx + store. The loader closes over the current store's batches.
  // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [location.state, counterStoreId, isEditing]);

  const addLine = async (med, { barcodeScanned = false, batchFromScan = null } = {}) => {
    const batches = await loadBatchesForMedicine(med.id);
    let nearest = batches[0] || null;
    if (batchFromScan) {
      nearest = batches.find((b) => b.id === batchFromScan.id) || batchFromScan;
    } else if (med.matched_as === 'batch' && med.batch_id) {
      nearest = batches.find((b) => b.id === med.batch_id) || {
        id: med.batch_id,
        batch_number: med.batch_number,
        expiry_date: med.expiry_date,
        quantity_in_stock: med.store_stock_qty ?? 0,
      };
    }
    const lineIndex = items.length;
    const defaultTier = defaultTierFor(customer.payment_type);
    setItems(s => [...s, {
      medicine: med,
      qty_tabs: 1,
      qty_strips: '',
      rate_tier: defaultTier,
      discount_pct: med.item_discount_pct || med.default_discount_pct || '',
      batch_id: nearest?.id || null,
      batch: nearest,
      batches,
      auto_batch: !nearest,
      batch_number: nearest?.batch_number || null,
      barcode_scanned: barcodeScanned,
    }]);
    const specificBatch = Boolean(batchFromScan) || (med.matched_as === 'batch' && med.batch_id);
    if (batches.length > 0 && !specificBatch) {
      setBatchPick({ lineIndex, medicine: med, batches, loading: false, rateOnly: false });
    }
    setLookupQ(''); setLookupResults([]);
  };

  const addPackage = async (pkg) => {
    const rawItems = Array.isArray(pkg?.items) ? pkg.items : [];
    if (!rawItems.length) {
      toast({ variant: 'destructive', title: 'This package has no medicines' });
      return;
    }
    const tier = defaultTierFor(customer.payment_type);
    const built = [];
    const skipped = [];
    for (const item of rawItems) {
      const med = item.medicine;
      const label = med?.name || 'Medicine';
      if (!med?.id || med.is_active === false || med.is_hidden) {
        skipped.push(label);
        continue;
      }
      const qty = parseFloat(item.quantity);
      if (!qty || qty <= 0) {
        skipped.push(label);
        continue;
      }
      const batches = await loadBatchesForMedicine(med.id);
      const src = linePricingSource({ medicine: med, batch: null });
      const normalized = normalizeTabQtyToStrips(qty, 0, src);
      const need = combinedBaseQty(normalized.qty_tabs, normalized.qty_strips, src);
      const nearest = batches[0] || null;
      const pinned = nearest && (parseFloat(nearest.quantity_in_stock) || 0) + 1e-9 >= need
        ? nearest
        : null;
      built.push({
        medicine: med,
        qty_tabs: normalized.qty_tabs,
        qty_strips: normalized.qty_strips || '',
        rate_tier: tier,
        discount_pct: '',
        batch_id: pinned?.id || null,
        batch: pinned,
        batches,
        auto_batch: !pinned,
        batch_number: pinned?.batch_number || nearest?.batch_number || null,
        barcode_scanned: false,
        package_id: pkg.id,
        package_name: pkg.name,
      });
    }
    if (!built.length) {
      toast({
        variant: 'destructive',
        title: 'Could not add package',
        description: skipped.length ? skipped.join(', ') : 'No sellable medicines',
      });
      return;
    }
    const priced = (ln) => lineGrossBeforeDiscount(ln.batch_id ? ln : { ...ln, batch: null });
    const list = built.reduce((sum, ln) => sum + priced(ln), 0);
    const target = roundMoney(parseFloat(pkg.package_price) || 0);
    let description = `${built.length} medicine${built.length === 1 ? '' : 's'}`;
    if (list > 0.009 && target + 0.009 < list) {
      const pct = Math.min(100, roundMoney((1 - target / list) * 100));
      built.forEach((ln) => { ln.discount_pct = pct; });
      description = `${description} at package price ₹${target.toFixed(2)}`;
    } else if (target > list + 0.009 && list > 0) {
      description = `${description} at current rates. Package price ₹${target.toFixed(2)} is above the current total of ₹${roundMoney(list).toFixed(2)}.`;
    }
    if (skipped.length) description = `${description}. Skipped: ${skipped.join(', ')}`;
    setItems((s) => [...s, ...built]);
    setLookupQ('');
    setLookupResults([]);
    toast({ title: `${pkg.name} added`, description });
  };

  const pickLookupHit = (hit) => {
    if (hit?.kind === 'package') addPackage(hit);
    else addLine(hit);
  };

  const tryBarcodeScan = async (code) => {
    const trimmed = (code || '').trim();
    if (!trimmed || !counterStoreId) return false;
    try {
      const params = { store_id: counterStoreId, barcode: trimmed };
      if (!isLikelyFullBarcode(trimmed)) {
        params.q = trimmed;
      }
      const r = await axios.get('/api/pharmacy/medicines/lookup', { params });
      const matches = r.data || [];
      if (matches.length === 1) {
        await addLine(matches[0], { barcodeScanned: isLikelyFullBarcode(trimmed) });
        return true;
      }
    } catch { /* fall through */ }
    return false;
  };

  const updateLine = (i, patch) => {
    const cur = items[i];
    // An admin approval is bound to the line's batch: switching batch voids it.
    const voidsApproval = !!cur?.rate_override_approval
      && Object.prototype.hasOwnProperty.call(patch, 'batch_id')
      && (patch.batch_id || null) !== (cur.rate_override_approval_batch_id || null)
      && !Object.prototype.hasOwnProperty.call(patch, 'rate_override_approval');
    if (voidsApproval) {
      toast({
        title: 'Rate change removed',
        description: `${cur.medicine?.name || 'Line'}: batch changed — ask the admin to approve the rate again.`,
      });
    }
    setItems(s => s.map((x, idx) => (
      idx === i ? { ...x, ...patch, ...(voidsApproval ? RATE_OVERRIDE_RESET : {}) } : x
    )));
  };
  const removeLine = (i) => setItems(s => s.filter((_, idx) => idx !== i));

  const openBatchPick = async (lineIndex, { rateOnly = false } = {}) => {
    const ln = items[lineIndex];
    if (!ln?.medicine?.id) return;
    setBatchPick({ lineIndex, medicine: ln.medicine, batches: ln.batches || [], loading: true, rateOnly });
    const batches = await loadBatchesForMedicine(ln.medicine.id, { forLine: ln });
    updateLine(lineIndex, { batches });
    setBatchPick({ lineIndex, medicine: ln.medicine, batches, loading: false, rateOnly });
  };

  const closeBatchPick = () => setBatchPick(null);

  const applySaleBatch = (batch, rateTier = 'A') => {
    if (batchPick?.lineIndex == null) return;
    const i = batchPick.lineIndex;
    const ln = items[i];
    const mergedBatches = ln?.batches?.some((b) => b.id === batch.id)
      ? ln.batches
      : [batch, ...(ln?.batches || [])];
    updateLine(i, {
      batch_id: batch.id,
      batch,
      batch_number: batch.batch_number || null,
      auto_batch: false,
      rate_tier: rateTier,
      batches: mergedBatches,
    });
    closeBatchPick();
  };

  const applySaleAutoBatch = (rateTier = 'A') => {
    if (batchPick?.lineIndex == null) return;
    const i = batchPick.lineIndex;
    const ln = items[i];
    const nearest = (ln?.batches || batchPick?.batches || [])[0] || null;
    updateLine(i, {
      batch_id: null,
      batch: nearest,
      batch_number: nearest?.batch_number || null,
      auto_batch: true,
      rate_tier: rateTier,
    });
    closeBatchPick();
  };

  const applyRateOnly = (rateTier) => {
    if (batchPick?.lineIndex == null) return;
    updateLine(batchPick.lineIndex, { rate_tier: rateTier });
    closeBatchPick();
  };

  const setPaymentType = (v) => {
    setCustomer((s) => ({ ...s, payment_type: v }));
    if (!useDefaultRates) return;
    const nextTier = defaultTierFor(v);
    setItems((lines) => lines.map((ln) => ({ ...ln, rate_tier: nextTier })));
  };

  const handleQtyTabsChange = (i, raw) => {
    const ln = items[i];
    if (!ln) return;
    const parsed = raw === '' ? 0 : parseFloat(raw);
    const tabs = Number.isNaN(parsed) ? 0 : parsed;
    const src = linePricingSource(ln);
    updateLine(i, tabEntryToStrips(tabs, ln.qty_strips, src));
  };

  const hsnForMedicine = (medicine) => {
    if (!medicine?.hsn_id) return null;
    return hsnList.find((h) => h.id === medicine.hsn_id) || null;
  };

  const saleLineGrossBeforeDisc = (ln) => lineGrossBeforeDiscount(ln);

  const calcSaleLine = (ln) => {
    const base = saleLineGrossBeforeDisc(ln);
    const afterDisc = calcLineSubtotal(ln);
    const hsn = hsnForMedicine(ln.medicine);
    const { taxable, tax, total } = computeLineTax(afterDisc, hsnTotalTaxPct(hsn), taxMode);
    return { base, afterDisc, taxable, tax, total };
  };

  const lineTotals = items.reduce((acc, ln) => {
    const c = calcSaleLine(ln);
    return {
      sub: roundMoney(acc.sub + c.base),
      lineDisc: roundMoney(acc.lineDisc + (c.base - c.afterDisc)),
      tax: roundMoney(acc.tax + c.tax),
      linesGrand: roundMoney(acc.linesGrand + c.total),
    };
  }, { sub: 0, lineDisc: 0, tax: 0, linesGrand: 0 });

  const billDiscAmt = roundMoney(Math.min(parseFloat(billDiscountAmount) || 0, lineTotals.linesGrand));
  const totals = {
    sub: lineTotals.sub,
    lineDisc: lineTotals.lineDisc,
    billDisc: billDiscAmt,
    disc: roundMoney(lineTotals.lineDisc + billDiscAmt),
    tax: lineTotals.tax,
    grand: roundMoney(Math.max(0, lineTotals.linesGrand - billDiscAmt)),
  };

  const lineNeedQty = (ln) => combinedBaseQty(ln.qty_tabs, ln.qty_strips, linePricingSource(ln));

  const stockIssues = useMemo(() => {
    return items.map((ln) => {
      if (!lineHasStockIssue(ln, items, isEditing, lineNeedQty)) return null;
      const need = lineNeedQty(ln);
      let avail = 0;
      if (ln.batch_id && ln.batch) {
        avail = lineEditStoreStock(ln, items, isEditing, lineNeedQty);
      } else {
        avail = ln.medicine?.store_stock_qty ?? 0;
      }
      return { ln, need, avail, master: ln.medicine?.master_stock_qty ?? 0 };
    }).filter(Boolean);
  }, [items, isEditing]);

  const canRequestTransfer = hasPerm('create_transfer');

  const requestTransfer = (issue) => {
    navigate('/dashboard/pharmacy/transfers/new', {
      state: {
        toStoreId: activeStoreId,
        medicineId: issue.ln.medicine.id,
        medicineName: issue.ln.medicine.name,
        qty: issue.need,
        returnPath: '/dashboard/pharmacy/sales-counter',
      },
    });
  };

  // POS errors go to the bottom-right toast stack only (no banners in the header).
  // Stock problems are toasted once per medicine/qty, debounced so typing a
  // quantity doesn't fire a toast per keystroke.
  const toastedStockKeys = useRef(new Set());
  useEffect(() => {
    if (loadingEdit) return undefined;
    const timer = setTimeout(() => {
      const current = new Set();
      stockIssues.forEach((issue) => {
        const key = `${issue.ln.medicine.id}:${issue.ln.batch_id || ''}:${issue.need}`;
        current.add(key);
        if (toastedStockKeys.current.has(key)) return;
        const canTransfer = canRequestTransfer && issue.master > 0 && !isEditing;
        toast({
          variant: 'destructive',
          title: `Not enough stock at ${activeStore?.code || 'this store'}`,
          description: `${issue.ln.medicine.name}: need ${issue.need}, have ${issue.avail}`
            + (issue.master > 0 ? ` (master has ${issue.master})` : ''),
          action: canTransfer ? (
            <ToastAction altText="Request transfer" onClick={() => requestTransfer(issue)}>
              Request transfer
            </ToastAction>
          ) : undefined,
        });
      });
      toastedStockKeys.current = current;
    }, 600);
    return () => clearTimeout(timer);
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [stockIssues, loadingEdit]);

  const noStoreToasted = useRef(false);
  useEffect(() => {
    if (counterStoreId || loadingEdit || noStoreToasted.current) return;
    const timer = setTimeout(() => {
      noStoreToasted.current = true;
      toast({
        variant: 'destructive',
        title: 'No pharmacy store for your account',
        description: 'Ask an administrator to assign you to a store under Pharmacy → Stores.',
      });
    }, 800);
    return () => clearTimeout(timer);
  }, [counterStoreId, loadingEdit, toast]);

  const validateSaleForm = () => {
    if (!counterStoreId) {
      toast({ variant: 'destructive', title: 'Select a pharmacy store first' });
      return false;
    }
    if (items.length === 0) {
      toast({ variant: 'destructive', title: 'Add at least one item' });
      return false;
    }
    const invalid = items.find(ln => lineNeedQty(ln) <= 0);
    if (invalid) {
      toast({ variant: 'destructive', title: 'Enter tab or strip qty on each line' });
      return false;
    }
    if (stockIssues.length > 0) {
      toast({
        variant: 'destructive',
        title: 'Insufficient stock at this store',
        description: `${stockIssues[0].ln.medicine.name}: need ${stockIssues[0].need}, have ${stockIssues[0].avail}`,
      });
      return false;
    }
    if (items.some((ln) => medicineNeedsDoctor(ln.medicine)) && !String(customer.doctor_name || '').trim()) {
      setPatientPanelOpen(true);
      toast({
        variant: 'destructive',
        title: 'Doctor name is required for scheduled drugs',
      });
      return false;
    }
    return true;
  };

  const handleSaveClick = () => {
    if (!validateSaleForm()) return;
    if (isEditing) {
      setEditReason('');
      setEditReasonOpen(true);
      return;
    }
    submitSale();
  };

  const confirmEditSale = () => {
    if (!editReason.trim()) {
      toast({ variant: 'destructive', title: 'Enter a reason for this edit' });
      return;
    }
    setEditReasonOpen(false);
    submitSale();
  };

  const submitSale = async () => {
    if (!validateSaleForm()) return;
    if (!isEditing && billingMode === 'cash_at_pharmacy' && amountReceived !== ''
        && (Number(amountReceived) < 0 || Number(amountReceived) > totals.grand + 0.009)) {
      toast({ variant: 'destructive', title: 'Check amount received', description: `Enter between ₹0 and ₹${totals.grand.toFixed(2)}` });
      return;
    }
    if (isEditing && !editReason.trim()) {
      setEditReasonOpen(true);
      return;
    }
    setSubmitting(true);
    try {
      const payload = {
        ...customer,
        prescription_id: items.some((ln) => ln.prescription_item_id)
          ? (activePrescription?.id || null)
          : null,
        store_id: counterStoreId,
        billing_mode: billingMode,
        tax_mode: taxMode,
        bill_discount_amount: billDiscAmt,
        ...(!isEditing && billingMode === 'cash_at_pharmacy' ? {
          payment_method: tenderMethod,
          ...(amountReceived !== '' ? { amount_paid: roundMoney(Number(amountReceived) || 0) } : {}),
        } : {}),
        items: items.map(ln => ({
          medicine_id: ln.medicine.id,
          prescription_item_id: ln.prescription_item_id || null,
          qty_tabs: parseFloat(ln.qty_tabs) || 0,
          qty_strips: parseFloat(ln.qty_strips) || 0,
          rate_tier: ln.rate_tier,
          discount_pct: parseFloat(ln.discount_pct || 0),
          batch_id: ln.batch_id || null,
          barcode_scanned: !!ln.barcode_scanned,
          ...(lineOverrideStripRate(ln) != null ? {
            rate: lineOverrideStripRate(ln),
            rate_override_reason: (ln.rate_override_reason || '').trim() || null,
            ...(ln.rate_override_approval ? { rate_override_approval: ln.rate_override_approval } : {}),
          } : {}),
        })),
      };
      const r = isEditing
        ? await axios.put(`/api/pharmacy/sales/${editingSale.id}`, { ...payload, reason: editReason.trim() })
        : await axios.post('/api/pharmacy/sales', payload);
      const d = r.data || {};
      toast({
        title: isEditing
          ? `Sale ${d.sale_number} updated (₹${d.grand_total})`
          : d.billing_mode === 'inpatient_bill'
            ? `Sale ${d.sale_number} added to inpatient bill`
            : `Sale ${d.sale_number} saved (₹${d.grand_total})`,
        description: !isEditing && d.billing_mode === 'inpatient_bill'
          ? 'Patient pays at discharge or interim bill'
          : (!isEditing && Number(d.balance_due) > 0
            ? `Received ₹${Number(d.amount_paid || 0).toFixed(2)} · balance ₹${Number(d.balance_due).toFixed(2)} on credit`
            : undefined),
      });
      setPreviewSaleId(d.id);
      if (isEditing) {
        navigate('/dashboard/pharmacy/sales');
        return;
      }
      setLastSale(d);
      setItems([]);
      clearCartStorage();
      explicitRxRef.current = null;
      explicitStoreRef.current = null;
      loadedDispenseKey.current = '';
      setSelectedPatient(null);
      setPatientPrescriptions([]);
      setActivePrescription(null);
      setBillingMode('cash_at_pharmacy');
      setTaxMode(defaultSalesTaxMode);
      setBillDiscountAmount('');
      setAmountReceived('');
      setTenderMethod('cash');
      setAdmissionDraft('');
      setAdmissionMatches([]);
      setAdmissionMiss(false);
      setCustomer({ patient_phone: '', patient_ip_id: '', patient_name: '', patient_address: '', doctor_number: '', doctor_name: '', payment_type: 'cash' });
    } catch (e) {
      toast({ variant: 'destructive', title: isEditing ? 'Update failed' : 'Sale failed', description: errMsg(e) });
    } finally { setSubmitting(false); }
  };

  const setC = (k, v) => setCustomer(s => ({ ...s, [k]: v }));

  const patientSummary = selectedPatient
    ? (customer.patient_name || 'Patient linked')
    : customer.patient_name
      ? customer.patient_name
      : 'Walk-in (optional)';

  const compactInput = 'h-8 text-sm';
  const numberInputClass = `h-8 w-full min-w-0 text-center px-1 ${pharmacyNoSpinInputClass}`;

  const resetSale = () => {
    if (isEditing) {
      navigate('/dashboard/pharmacy/sales');
      return;
    }
    setItems([]);
    setLastSale(null);
    explicitRxRef.current = null;
    explicitStoreRef.current = null;
    loadedDispenseKey.current = '';
    setSelectedPatient(null);
    setPatientPrescriptions([]);
    setActivePrescription(null);
    setBillingMode('cash_at_pharmacy');
    setTaxMode(defaultSalesTaxMode);
    setBillDiscountAmount('');
    setAdmissionDraft('');
    setAdmissionMatches([]);
    setAdmissionMiss(false);
    clearCartStorage();
    setCustomer({
      patient_phone: '',
      patient_ip_id: '',
      patient_name: '',
      patient_address: '',
      doctor_number: '',
      doctor_name: '',
      payment_type: 'cash',
    });
  };

  return (
    <div className="flex flex-col flex-1 min-h-0 gap-2">
      {loadingEdit ? (
        <p className="text-center py-12 text-sm text-gray-500">Loading sale…</p>
      ) : (
      <>
      <FormNavContainer mode="grid" className="grid grid-cols-1 xl:grid-cols-[minmax(280px,320px)_1fr] grid-rows-[auto_minmax(0,1fr)] xl:grid-rows-none gap-2 items-stretch flex-1 min-h-0">
      <Card className="order-2 xl:order-2 min-w-0 min-h-0 flex flex-col overflow-hidden rounded-none xl:rounded-lg border-x-0 xl:border-x">
        <CardHeader className="py-2 px-3 shrink-0 space-y-0">
          <div className="flex items-center justify-between gap-2 flex-wrap">
            <CardTitle className="text-base">
              {isEditing
                ? `Edit Sale ${editingSale?.sale_number || ''}`
                : activePrescription
                  ? `Dispense ${activePrescription.prescription_number}`
                  : 'Add Items'}
            </CardTitle>
            <div className="flex items-center gap-1.5 flex-wrap justify-end">
              <PharmacyStoreSelector compact posMode={storeLocked || !!activeStore} />
              {lastSale && (
                <Button size="sm" variant="outline" className="h-8" onClick={() => setPreviewSaleId(lastSale.id)}>
                  <Printer className="h-3 w-3 sm:mr-1" />
                  <span className="hidden sm:inline">Print</span>
                </Button>
              )}
              <Button size="sm" variant="outline" className="h-8" onClick={resetSale}>{isEditing ? 'Cancel' : 'Reset'}</Button>
              <Button
                size="sm"
                className="h-8"
                onClick={handleSaveClick}
                disabled={submitting || items.length === 0 || !counterStoreId || stockIssues.length > 0}
              >
                <Receipt className="h-3.5 w-3.5 sm:mr-1" />
                <span className="hidden sm:inline">{isEditing ? 'Update Sale' : 'Save Sale'}</span>
                <span className="sm:hidden">{isEditing ? 'Update' : 'Save'}</span>
              </Button>
            </div>
          </div>
        </CardHeader>
        <CardContent className="pt-0 px-3 pb-3 flex flex-col min-h-0 flex-1 overflow-hidden">
          <div className="flex gap-2 items-end mb-2 shrink-0">
            <div className="flex-1 relative">
              <Label className="text-xs">Search / Scan barcode</Label>
              <Search className="absolute left-2 top-8 h-4 w-4 text-gray-400" />
              <Input className={`pl-8 ${compactInput}`} placeholder="Medicine, package, code, or barcode…"
                value={lookupQ}
                disabled={!counterStoreId}
                onChange={e => onLookupChange(e.target.value)}
                onKeyDown={async (e) => {
                  if (e.key !== 'Enter') return;
                  e.preventDefault();
                  if (lookupResults.length === 1) {
                    pickLookupHit(lookupResults[0]);
                    return;
                  }
                  const scanned = await tryBarcodeScan(lookupQ);
                  if (!scanned && lookupResults.length === 0 && lookupQ.trim().length >= 8) {
                    openMedicineCreate();
                  }
                }}
                {...{ [NAV_SKIP_ATTR]: '' }}
              />
              {lookupResults.length > 0 && (
                <div className="absolute z-10 left-0 right-0 mt-1 border bg-white rounded shadow-lg max-h-64 overflow-y-auto">
                  {lookupResults.map(m => (
                    m.kind === 'package' ? (
                      <div key={`pkg-${m.id}`} className="px-3 py-2 hover:bg-gray-100 cursor-pointer text-sm" onClick={() => pickLookupHit(m)}>
                        <div className="font-medium flex items-center justify-between gap-2">
                          <span>{m.name}</span>
                          <Badge className="text-[10px] shrink-0 bg-blue-100 text-blue-800">Package</Badge>
                        </div>
                        <div className="text-xs text-gray-500">
                          {m.package_code} · {m.item_count} medicines · ₹{Number(m.package_price || 0).toFixed(2)}
                        </div>
                        <div className="text-[11px] text-gray-400 truncate">
                          {(m.items || []).slice(0, 4).map((it) => `${it.medicine?.name || 'Item'} ×${it.quantity}`).join(', ')}
                          {(m.items || []).length > 4 ? ` +${m.items.length - 4}` : ''}
                        </div>
                      </div>
                    ) : (
                    <div key={`med-${m.id}`} className="px-3 py-2 hover:bg-gray-100 cursor-pointer text-sm" onClick={() => pickLookupHit(m)}>
                      <div className="font-medium flex items-center justify-between gap-2">
                        <span>{m.name}</span>
                        <Badge variant={m.store_stock_qty > 0 ? 'secondary' : 'destructive'} className="text-[10px] shrink-0">
                          Store: {m.store_stock_qty ?? 0}
                        </Badge>
                      </div>
                      <div className="text-xs text-gray-500">
                        {m.medicine_code} · {formatRatesHint(m)}
                        {m.matched_as === 'batch' && m.batch_number && (
                          <span className="text-blue-700"> · Batch {m.batch_number}</span>
                        )}
                        {(m.barcode || m.batch_barcode) && (
                          <span> · {m.batch_barcode || m.barcode}</span>
                        )}
                        {(m.master_stock_qty ?? 0) > 0 && m.store_stock_qty <= 0 && (
                          <span className="text-amber-600"> · Master: {m.master_stock_qty}</span>
                        )}
                      </div>
                    </div>
                    )
                  ))}
                  <div className="px-3 py-2 border-t bg-gray-50">
                    <Button type="button" size="sm" variant="ghost" className="w-full text-blue-700" onClick={openMedicineCreate}>
                      <Plus className="h-4 w-4 mr-1.5" /> Add new medicine
                    </Button>
                  </div>
                </div>
              )}
              {lookupQ.length >= 2 && !searching && lookupResults.length === 0 && (
                <div className="absolute z-10 left-0 right-0 mt-1 border bg-white rounded shadow-lg p-3 text-center space-y-2">
                  <p className="text-sm text-gray-500">No medicines or packages found for &ldquo;{lookupQ.trim()}&rdquo;</p>
                  <Button type="button" size="sm" variant="outline" onClick={openMedicineCreate}>
                    <Plus className="h-4 w-4 mr-1.5" /> Add new medicine
                  </Button>
                </div>
              )}
            </div>
          </div>

          <div className="flex-1 min-h-0 overflow-y-auto overflow-x-auto">
          {items.length === 0 ? (
            <p className="text-center py-4 text-sm text-gray-500">No items yet — search above or scan a barcode.</p>
          ) : (
            <FormNavContainer mode="table">
              <table className="w-full text-sm table-fixed">
                <colgroup>
                  <col className="w-[24%]" />
                  <col className="w-[26%]" />
                  <col className="w-[72px]" />
                  <col className="w-[72px]" />
                  <col className="w-[72px]" />
                  <col className="w-[84px]" />
                  <col className="w-[36px]" />
                </colgroup>
                <thead><tr className="border-b text-left text-gray-600">
                  <th className="py-2 pr-1">Medicine</th>
                  <th className="py-2 pl-0 pr-2">Batch</th>
                  <th className="py-2 px-1 text-center">Qty Tab</th>
                  <th className="py-2 px-1 text-center">Qty Strip</th>
                  <th className="py-2 px-1 text-center">Disc %</th>
                  <th className="py-2 pl-2 text-right">Subtotal</th>
                  <th className="py-2"></th>
                </tr></thead>
                <tbody>
                  {items.map((ln, i) => {
                    const pricing = linePricingSource(ln);
                    const batches = ln.batches || [];
                    const isAuto = Boolean(ln.auto_batch) || !ln.batch_id;
                    const batchLabel = ln.batch?.batch_number
                      || ln.batch_number
                      || (ln.batch_id ? `Batch #${ln.batch_id}` : null);
                    const batchSummary = !isEditing && ln.batch ? formatBatchSummary(ln.batch) : null;
                    const rateLabel = `Rate ${ln.rate_tier || 'A'}`;
                    return (
                    <tr key={i} className="border-b">
                      <td className="py-2 pr-1 align-top">
                        <div className="font-medium leading-tight">{ln.medicine.name}</div>
                        <div className="text-xs text-gray-500 mt-0.5">{ln.medicine.medicine_code}</div>
                        {ln.package_name && (
                          <div className="text-[10px] text-blue-700 mt-0.5">Package: {ln.package_name}</div>
                        )}
                        {!isEditing && (
                          <>
                            <div className="text-[10px] text-gray-500">{formatRatesHint(ln.medicine, ln.rate_tier, ln.batch)}</div>
                            {pricing.strip_conversion_factor > 1 && (
                              <div className="text-[10px] text-gray-400">{pricing.strip_conversion_factor} tabs/strip</div>
                            )}
                            <div className="text-[10px] text-gray-500">
                              {ln.batch_id ? 'Batch' : 'Store'} stock: {ln.batch_id && ln.batch
                                ? (ln.batch.quantity_in_stock ?? 0)
                                : (ln.medicine?.store_stock_qty ?? 0)}
                            </div>
                          </>
                        )}
                      </td>
                      <td className="py-2 pl-0 pr-2 align-top">
                        {(batches.length > 0 || ln.batch || isEditing) ? (
                          <div className="flex items-start gap-1 min-w-0">
                            <button
                              type="button"
                              className="text-left text-xs leading-tight flex-1 min-w-0 hover:text-blue-700 focus:outline-none focus-visible:underline"
                              onClick={() => openBatchPick(i)}
                              {...navCellProps(i, 0)}
                            >
                              {isEditing ? (
                                <span className="flex flex-col items-start gap-0.5 min-w-0">
                                  <span className="font-medium break-all text-gray-900">
                                    {isAuto && batchLabel
                                      ? `Auto · ${batchLabel}`
                                      : (batchLabel || 'Pick batch')}
                                  </span>
                                  <span className="text-[10px] text-blue-700">{rateLabel}</span>
                                </span>
                              ) : batchSummary ? (
                                <span className="flex flex-col items-start gap-0.5 min-w-0">
                                  <span className="font-medium break-all text-gray-900">
                                    {isAuto ? `Auto · ${batchSummary.title}` : batchSummary.title}
                                  </span>
                                  {batchSummary.meta && (
                                    <span className="text-[10px] text-gray-500 break-words">{batchSummary.meta}</span>
                                  )}
                                  <span className="text-[10px] text-blue-700">{rateLabel}</span>
                                </span>
                              ) : (
                                <span className="flex flex-col items-start gap-0.5 text-gray-700">
                                  <span>{batchLabel ? `Auto · ${batchLabel}` : 'Auto (nearest expiry)'}</span>
                                  <span className="text-[10px] text-blue-700">{rateLabel}</span>
                                </span>
                              )}
                            </button>
                            {canSelectRateTier && (
                              <Button
                                type="button"
                                size="sm"
                                variant="ghost"
                                className="h-7 w-7 p-0 shrink-0 text-blue-700 hover:text-blue-900"
                                title="Change rate tier"
                                onClick={() => openBatchPick(i, { rateOnly: true })}
                              >
                                <Pencil className="h-3 w-3" />
                              </Button>
                            )}
                          </div>
                        ) : (
                          <span className="text-xs text-gray-400">No stock batches</span>
                        )}
                      </td>
                      <td className="py-2 px-1 align-top">
                        <Input className={numberInputClass} type="number" min="0" step={ln.medicine.decimal_supported ? '0.5' : '1'}
                          value={displayPharmacyNumericInput(ln.qty_tabs)}
                          onChange={e => handleQtyTabsChange(i, e.target.value)}
                          {...navCellProps(i, 1)} />
                      </td>
                      <td className="py-2 px-1 align-top">
                        {supportsStripSale(pricing) ? (
                          <Input className={numberInputClass} type="number" min="0" step="1"
                            value={displayPharmacyNumericInput(ln.qty_strips)}
                            onChange={e => updateLine(i, { qty_strips: e.target.value })}
                            {...navCellProps(i, 2)} />
                        ) : (
                          <span className="text-xs text-gray-400 block text-center">—</span>
                        )}
                      </td>
                      <td className="py-2 px-1 align-top">
                        <Input className={numberInputClass} type="number" min="0" max="100" step="0.01"
                          value={displayPharmacyNumericInput(ln.discount_pct)} onChange={e => updateLine(i, { discount_pct: e.target.value })}
                          {...navCellProps(i, 3)} />
                      </td>
                      <td className="py-2 pl-2 text-right align-top whitespace-nowrap">
                        <div>₹{calcSaleLine(ln).total.toFixed(2)}</div>
                        {(() => {
                          const overrideRate = lineOverrideStripRate(ln);
                          const catalogRate = lineCatalogStripRate(ln);
                          const unit = supportsStripSale(pricing) ? '/strip' : '';
                          const rateText = overrideRate != null ? (
                            <span className="inline-flex flex-col items-end leading-tight">
                              <span className="text-gray-400 line-through">₹{catalogRate.toFixed(2)}{unit}</span>
                              <span className="text-amber-700 font-medium">₹{overrideRate.toFixed(2)}{unit}</span>
                            </span>
                          ) : (
                            <span>₹{catalogRate.toFixed(2)}{unit}</span>
                          );
                          return (
                            <div className="text-[10px] text-gray-500 mt-0.5 flex flex-col items-end gap-0.5">
                              <button
                                type="button"
                                className="hover:text-blue-700 focus:outline-none focus-visible:underline"
                                title={isRateAdmin ? 'Change rate for this sale' : 'Change rate for this sale (needs admin approval)'}
                                {...{ [NAV_SKIP_ATTR]: '' }}
                                onClick={() => setRateEditIndex(i)}
                              >
                                {rateText}
                              </button>
                              {overrideRate != null && (
                                <Badge
                                  variant="outline"
                                  className="px-1 py-0 text-[9px] border-amber-400 text-amber-700"
                                  title={ln.rate_override_reason || 'Rate changed for this sale'}
                                >
                                  edited
                                </Badge>
                              )}
                              {overrideRate != null && ln.rate_override_approved_by && (
                                <span className="text-[9px] text-amber-700" title="Admin who approved this rate">
                                  approved by {ln.rate_override_approved_by}
                                </span>
                              )}
                            </div>
                          );
                        })()}
                      </td>
                      <td className="py-2 align-top">
                        <Button size="sm" variant="ghost" className="h-8 w-8 p-0" onClick={() => removeLine(i)}><Trash2 className="h-3 w-3 text-red-500" /></Button>
                      </td>
                    </tr>
                  );})}
                </tbody>
              </table>
            </FormNavContainer>
          )}
          </div>

          {!isEditing && (
            <p className="text-xs text-gray-500 mt-2 shrink-0">
              Sales deduct stock from the selected store only. If stock is at master, request a transfer first.
            </p>
          )}
        </CardContent>
      </Card>

      <div className="order-1 xl:order-1 flex flex-col min-w-0 min-h-0 h-full xl:max-h-none bg-card border border-border rounded-none xl:rounded-lg overflow-hidden">
        <div className="shrink-0">
        <div className="py-2 px-3 border-b">
          <button
            type="button"
            className="flex w-full items-center justify-between gap-2 text-left xl:pointer-events-none"
            onClick={() => setPatientPanelOpen((o) => !o)}
          >
            <CardTitle className="text-base flex items-center gap-2">
              <User className="h-4 w-4 text-gray-500" />
              Patient & Doctor
            </CardTitle>
            <span className="xl:hidden flex items-center gap-2 min-w-0">
              <span className="text-xs text-gray-500 truncate max-w-[140px]">{patientSummary}</span>
              {patientPanelOpen ? <ChevronUp className="h-4 w-4 shrink-0" /> : <ChevronDown className="h-4 w-4 shrink-0" />}
            </span>
          </button>
        </div>
        <div className={`px-3 pb-3 pt-0 space-y-2 ${patientPanelOpen ? 'block' : 'hidden'} xl:block`}>
          <PatientSearchPicker
            value={selectedPatient}
            onChange={handlePatientChange}
            label="Patient"
            compact
            searchAdmissions
            placeholder="Name, phone, MRN, or admission ID…"
          />
          {selectedPatient && (
            <div className="rounded-md border bg-blue-50/60 px-2.5 py-2 text-xs">
              {loadingPrescription ? (
                <span className="text-blue-700">Loading prescription into the counter…</span>
              ) : (
                <div className="space-y-1.5">
                  {activePrescription && (
                    <p className="text-blue-800">
                      {activePrescription.prescription_number} is in the cart.
                      Click a batch to choose it, then adjust qty, rate, or discount and save.
                      {activePrescription.admission_id ? ' Inpatient medicines can be added to the admission bill.' : ''}
                    </p>
                  )}
                  {patientPrescriptions.length > 0 && (
                    <>
                      <div className="font-medium text-blue-900">
                        Pending prescription{patientPrescriptions.length > 1 ? 's' : ''}
                      </div>
                      <div className="flex flex-wrap gap-1.5">
                        {patientPrescriptions.map((rx) => (
                          <Button
                            key={rx.id}
                            type="button"
                            size="sm"
                            variant={activePrescription?.id === rx.id ? 'default' : 'outline'}
                            className="h-7 text-xs"
                            onClick={() => loadPrescriptionIntoPos(rx)}
                            disabled={loadingPrescription}
                          >
                            {rx.prescription_number} · {rx.items.length} item(s)
                          </Button>
                        ))}
                      </div>
                    </>
                  )}
                  {!activePrescription && patientPrescriptions.length === 0 && (
                    <span className="text-gray-500">No pending outpatient prescription found.</span>
                  )}
                </div>
              )}
            </div>
          )}
          <div className="grid grid-cols-2 gap-2">
            <div><Label className="text-xs">Phone</Label><Input className={compactInput} value={customer.patient_phone} onChange={e => setC('patient_phone', e.target.value)} /></div>
            <div className="relative">
              <Label className="text-xs">Admission ID</Label>
              <Input
                className={`${compactInput}${isEditing ? ' bg-gray-50' : ''}`}
                value={admissionDraft}
                readOnly={isEditing}
                placeholder={isEditing ? '—' : 'Type ADM-… or number'}
                onChange={(e) => onAdmissionInput(e.target.value)}
                onFocus={() => { admissionFocusedRef.current = true; }}
                onBlur={() => {
                  admissionFocusedRef.current = false;
                  setTimeout(() => setAdmissionMatches([]), 200);
                }}
                onKeyDown={(e) => {
                  if (e.key !== 'Enter' || isEditing) return;
                  e.preventDefault();
                  e.stopPropagation();
                  if (admissionTimer.current) clearTimeout(admissionTimer.current);
                  if (admissionMatches.length === 1) {
                    applyAdmissionPatient(admissionMatches[0]);
                    return;
                  }
                  runAdmissionSearch(admissionDraft, { pickSingle: true });
                }}
                {...{ [NAV_SKIP_ATTR]: '' }}
              />
              {admissionMatches.length > 0 && (
                <div className="absolute z-20 left-0 right-0 mt-1 border bg-white rounded shadow-lg max-h-48 overflow-y-auto">
                  {admissionMatches.map((p) => (
                    <button
                      key={p.patient_id || p.id}
                      type="button"
                      className="w-full text-left px-2.5 py-1.5 hover:bg-gray-100 text-xs border-b last:border-b-0"
                      onMouseDown={(e) => {
                        e.preventDefault();
                        applyAdmissionPatient(p);
                      }}
                    >
                      <div className="font-medium text-gray-900">{p.admission_number || `#${p.admission_id}`}</div>
                      <div className="text-gray-500">{[p.first_name, p.last_name].filter(Boolean).join(' ')}</div>
                    </button>
                  ))}
                </div>
              )}
              {!isEditing && admissionSearching && (
                <p className="text-[10px] text-gray-400 mt-0.5">Searching admission…</p>
              )}
              {!isEditing && admissionMiss && !admissionSearching && (
                <p className="text-[10px] text-amber-700 mt-0.5">No admission found.</p>
              )}
            </div>
            <div className="col-span-2"><Label className="text-xs">Patient Name</Label><Input className={compactInput} value={customer.patient_name} onChange={e => setC('patient_name', e.target.value)} /></div>
            <div className="col-span-2"><Label className="text-xs">Address</Label><Input className={compactInput} value={customer.patient_address} onChange={e => setC('patient_address', e.target.value)} /></div>
            <div><Label className="text-xs">Doctor #</Label><Input className={compactInput} value={customer.doctor_number} onChange={e => setC('doctor_number', e.target.value)} /></div>
            <div>
              <Label className="text-xs">Doctor Name{items.some((ln) => medicineNeedsDoctor(ln.medicine)) ? ' *' : ''}</Label>
              <Input
                className={`${compactInput}${items.some((ln) => medicineNeedsDoctor(ln.medicine)) && !String(customer.doctor_name || '').trim() ? ' border-red-300' : ''}`}
                value={customer.doctor_name}
                onChange={e => setC('doctor_name', e.target.value)}
              />
              {items.some((ln) => medicineNeedsDoctor(ln.medicine)) && (
                <p className="text-[10px] text-amber-700 mt-0.5">Required for scheduled drugs on this sale.</p>
              )}
            </div>
            <div>
              <Label className="text-xs">Payment</Label>
              <Select value={customer.payment_type} onValueChange={setPaymentType}>
                <SelectTrigger className={compactInput}><SelectValue /></SelectTrigger>
                <SelectContent>
                  <SelectItem value="cash">Cash</SelectItem>
                  <SelectItem value="credit">Credit</SelectItem>
                </SelectContent>
              </Select>
            </div>
            <div>
              <Label className="text-xs">Tax on rates</Label>
              <Select value={taxMode} onValueChange={setTaxMode}>
                <SelectTrigger className={compactInput}><SelectValue /></SelectTrigger>
                <SelectContent>
                  <SelectItem value="inclusive">Tax Include</SelectItem>
                  <SelectItem value="exclusive">Tax Exclude</SelectItem>
                </SelectContent>
              </Select>
            </div>
            {selectedPatient?.patient_id && (
              <div className="col-span-2">
                <Label className="text-xs">Billing</Label>
                <Select value={billingMode} onValueChange={setBillingMode}>
                  <SelectTrigger className={compactInput}><SelectValue /></SelectTrigger>
                  <SelectContent>
                    <SelectItem value="cash_at_pharmacy">Collect payment now</SelectItem>
                    <SelectItem value="inpatient_bill">Add to inpatient bill</SelectItem>
                  </SelectContent>
                </Select>
              </div>
            )}
          </div>
          {billingMode === 'inpatient_bill' && selectedPatient?.patient_id && (
            <p className="text-xs text-blue-700">
              Stock deducted now; payment on discharge bill.
            </p>
          )}
        </div>
        </div>

        <div className="flex-1 min-h-[200px] border-t bg-gray-50/40 flex flex-col justify-end px-4 py-4 space-y-2">
          <div className="flex justify-between text-sm text-gray-600">
            <span>Subtotal</span>
            <span>₹{totals.sub.toFixed(2)}</span>
          </div>
          {totals.lineDisc > 0 && (
            <div className="flex justify-between text-sm text-gray-600">
              <span>Line discount</span>
              <span>−₹{totals.lineDisc.toFixed(2)}</span>
            </div>
          )}
          <div className="flex items-center justify-between gap-2 text-sm text-gray-600">
            <Label className="text-sm text-gray-600 shrink-0">Bill discount ₹ (after tax)</Label>
            <Input
              className={`h-9 w-28 text-right ${pharmacyNoSpinInputClass}`}
              type="number"
              min="0"
              step="0.01"
              value={displayPharmacyNumericInput(billDiscountAmount)}
              onChange={(e) => setBillDiscountAmount(e.target.value)}
            />
          </div>
          {totals.billDisc > 0 && (
            <div className="flex justify-between text-sm text-gray-600">
              <span>Bill discount applied</span>
              <span>−₹{totals.billDisc.toFixed(2)}</span>
            </div>
          )}
          <div className="flex justify-between text-sm text-gray-600">
            <span>Tax ({taxMode === 'inclusive' ? 'included' : 'added'})</span>
            <span>{taxMode === 'inclusive' ? '' : '+'}₹{totals.tax.toFixed(2)}</span>
          </div>
          <div className="pt-3 mt-1 border-t flex justify-between items-end gap-3">
            <span className="text-base font-medium text-gray-700 pb-1">Grand Total</span>
            <span className="text-4xl font-bold tracking-tight text-gray-900 leading-none">
              ₹{totals.grand.toFixed(2)}
            </span>
          </div>
          {!isEditing && billingMode === 'cash_at_pharmacy' && totals.grand > 0 && (
            <div className="pt-2 mt-1 border-t grid grid-cols-2 gap-2 items-end">
              <div>
                <Label className="text-xs">Received now (₹)</Label>
                <Input
                  type="number" min="0" step="0.01" inputMode="decimal"
                  className="h-8 text-right"
                  value={amountReceived}
                  onChange={(e) => setAmountReceived(e.target.value)}
                  placeholder={customer.payment_type === 'credit' ? '0 (credit)' : totals.grand.toFixed(2)}
                />
              </div>
              <div>
                <Label className="text-xs">Tender</Label>
                <select className="h-8 w-full rounded-md border border-input bg-white px-2 text-sm"
                  value={tenderMethod} onChange={(e) => setTenderMethod(e.target.value)}>
                  <option value="cash">Cash</option>
                  <option value="upi">UPI</option>
                  <option value="card">Card</option>
                </select>
              </div>
              {(() => {
                const received = amountReceived === ''
                  ? (customer.payment_type === 'credit' ? 0 : totals.grand)
                  : Math.min(Number(amountReceived) || 0, totals.grand);
                const bal = roundMoney(totals.grand - received);
                return bal > 0 ? (
                  <p className="col-span-2 text-xs font-semibold text-amber-700 text-right">
                    Balance ₹{bal.toFixed(2)} goes on credit
                  </p>
                ) : null;
              })()}
            </div>
          )}
        </div>
      </div>
      </FormNavContainer>
      </>
      )}

      <PdfPreviewDialog
        open={!!previewSaleId}
        onClose={() => setPreviewSaleId(null)}
        title="Sale Invoice Preview"
        path={previewSaleId ? `/api/pharmacy/sales/${previewSaleId}/invoice/pdf` : null}
        filename="pharmacy-invoice.pdf"
        whatsapp={lastSale && lastSale.id === previewSaleId
          ? { kind: 'pharmacy_invoice', phone: lastSale.patient_phone, patientName: lastSale.patient_name }
          : null}
      />

      <Dialog open={editReasonOpen} onOpenChange={setEditReasonOpen}>
        <DialogContent className="max-w-md">
          <DialogHeader>
            <DialogTitle>Edit reason required</DialogTitle>
          </DialogHeader>
          <div className="space-y-2">
            <Label>Why are you changing sale {editingSale?.sale_number}?</Label>
            <Textarea
              rows={3}
              placeholder="e.g. wrong qty, batch correction, patient details"
              value={editReason}
              onChange={(e) => setEditReason(e.target.value)}
              onKeyDown={(e) => {
                if (e.key === 'Enter' && (e.metaKey || e.ctrlKey)) confirmEditSale();
              }}
            />
            <p className="text-xs text-gray-500">Stock is restored and re-deducted. This reason is saved in the audit log.</p>
          </div>
          <DialogFooter>
            <Button type="button" variant="outline" onClick={() => setEditReasonOpen(false)}>Cancel</Button>
            <Button type="button" onClick={confirmEditSale} disabled={submitting || !editReason.trim()}>
              Update Sale
            </Button>
          </DialogFooter>
        </DialogContent>
      </Dialog>

      <SaleRateOverrideDialog
        open={rateEditIndex != null && !!items[rateEditIndex]}
        line={rateEditIndex != null ? items[rateEditIndex] : null}
        requireApproval={!isRateAdmin}
        storeId={counterStoreId}
        onOpenChange={(open) => { if (!open) setRateEditIndex(null); }}
        onApply={(patch) => {
          if (rateEditIndex != null) updateLine(rateEditIndex, patch);
          setRateEditIndex(null);
        }}
      />

      <PharmacyBatchSelectDialog
        open={!!batchPick}
        onOpenChange={(open) => { if (!open) closeBatchPick(); }}
        medicine={batchPick?.medicine}
        manufacturer={
          batchPick?.medicine?.company_name
          || batchPick?.medicine?.manufacturer
          || ''
        }
        batches={batchPick?.batches || []}
        loading={batchPick?.loading}
        includeAutoOption
        showNewBatchOption={false}
        showRateTierStep={askRateOnBatchPick}
        rateOnly={!!batchPick?.rateOnly}
        initialRateTier={batchPick?.lineIndex != null
          ? (items[batchPick.lineIndex]?.rate_tier || defaultTierFor(customer.payment_type))
          : defaultTierFor(customer.payment_type)}
        initialAuto={batchPick?.lineIndex != null
          ? Boolean(items[batchPick.lineIndex]?.auto_batch) || !items[batchPick.lineIndex]?.batch_id
          : false}
        initialBatch={batchPick?.lineIndex != null ? (items[batchPick.lineIndex]?.batch || null) : null}
        onSelectBatch={applySaleBatch}
        onSelectAuto={applySaleAutoBatch}
        onSelectRateOnly={applyRateOnly}
        onCancel={closeBatchPick}
      />

      <QuickMedicineDialog
        open={medicineDialogOpen}
        onOpenChange={setMedicineDialogOpen}
        prefill={medicinePrefill}
        onCreated={handleMedicineCreated}
      />
    </div>
  );
}
