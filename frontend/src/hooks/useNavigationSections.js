import React, { useEffect, useState } from 'react';
import { getMyPermissions } from '../utils/myPermissions';
import {
  Home, Users, Calendar, CalendarClock, Package, Share2, Receipt, TrendingUp,
  FileText, TestTube, LayoutDashboard, BedDouble, Scissors, FileCheck,
  CalendarDays, CalendarRange, Sparkles, RotateCcw, Building2, Printer,
  BarChart3, ClipboardList, Shield, Database, ScrollText, Activity, Stethoscope,
  DownloadCloud, Pill, ShoppingCart, Boxes, Truck, BookOpen, LayoutGrid, Plus,
  Warehouse, Tags, Layers, Ruler, Percent, Link2, ArrowLeftRight, Store, Droplets,
  UtensilsCrossed, IndianRupee, Settings2, Undo2, UserCheck, PanelTop, Settings,
  CreditCard, Heart, Wallet, MessageCircle,
} from 'lucide-react';
import { PHARMACY_ROLE_NAMES } from './usePharmacyPermissions';
import { CANTEEN_ROLE_NAMES } from './useCanteenPermissions';

const I = (Icon) => <Icon className="h-[18px] w-[18px]" />;
const B = (Icon) => <Icon className="h-7 w-7" />;

const LAB_ADMIN_DASHBOARD_ROLES = ['lab_admin', 'hospital_admin', 'super_admin'];
const LAB_MODULE_ROLES = ['lab_admin', 'lab_technician', 'hospital_admin', 'super_admin'];

/** Normalize role entries from login/profile user objects or raw arrays. */
export function normalizeUserRoles(userOrRoles) {
  if (Array.isArray(userOrRoles)) {
    return userOrRoles.map((r) => (typeof r === 'string' ? r : r?.name)).filter(Boolean);
  }
  const r = userOrRoles?.roles;
  if (Array.isArray(r) && r.length > 0) {
    return r.map((x) => (typeof x === 'string' ? x : x?.name)).filter(Boolean);
  }
  return userOrRoles?.role ? [userOrRoles.role] : [];
}

export function canAccessLabAdminDashboard(roles) {
  const normalized = normalizeUserRoles(roles);
  return normalized.some((r) => LAB_ADMIN_DASHBOARD_ROLES.includes(r));
}

/** Selling rates on a lab test list. Lab technicians and reception do not see them. */
export function canSeeLabTestRates(roles) {
  return canAccessLabAdminDashboard(roles);
}

/** Overview + queue. Catalog pages still require canAccessLabAdminDashboard. */
export function canAccessLabModule(roles) {
  const normalized = normalizeUserRoles(roles);
  return normalized.some((r) => LAB_MODULE_ROLES.includes(r));
}

/**
 * Builds the same role+module-aware section list used by the sidebar and HomeGrid.
 * Single source of truth — keep both views in sync.
 *
 * @param {{ roles: string[], enabledModules: Record<string, boolean> }} args
 * @returns {{ sections: Array<{ label: string, items: Array<{ text, icon, bigIcon, path }> }> }}
 */
export function useNavigationSections({ roles: rawRoles, enabledModules }) {
  const roles = normalizeUserRoles(rawRoles);
  const hasRole = (r) => roles.includes(r);
  const hasAnyRole = (...r) => r.some((x) => roles.includes(x));
  const isLabStaff = hasAnyRole('lab_admin', 'lab_technician');
  const isDoctor = hasRole('doctor');
  const labEnabled = isLabStaff || !!enabledModules.lab;
  const outpatientEnabled = isDoctor || !!enabledModules.outpatient;

  const [permState, setPermState] = useState({
    loaded: !(enabledModules?.pharmacy || enabledModules?.physiotherapy),
    isAdmin: false,
    modules: {},
  });

  useEffect(() => {
    if (!enabledModules?.pharmacy && !enabledModules?.physiotherapy) {
      setPermState({ loaded: true, isAdmin: false, modules: {} });
      return;
    }
    let cancelled = false;
    getMyPermissions()
      .then((res) => {
        if (cancelled) return;
        setPermState({
          loaded: true,
          isAdmin: !!res.data?.is_admin,
          modules: res.data?.modules || {},
        });
      })
      .catch(() => {
        if (!cancelled) setPermState({ loaded: true, isAdmin: false, modules: {} });
      });
    return () => { cancelled = true; };
  }, [enabledModules?.pharmacy, enabledModules?.physiotherapy]);

  const hasModulePerm = (moduleName, key) => {
    if (permState.isAdmin) return true;
    const mods = permState.modules || {};
    if (mods['*']?.includes('*')) return true;
    const list = mods[moduleName] || [];
    return list.includes('*') || list.includes(key);
  };

  const hasPharmacyPerm = (key) => hasModulePerm('pharmacy', key);
  const hasPhysioPerm = (key) => hasModulePerm('physiotherapy', key);

  const hasPharmacyAccess = enabledModules.pharmacy && (
    hasAnyRole(...PHARMACY_ROLE_NAMES)
    || (permState.modules.pharmacy && permState.modules.pharmacy.length > 0)
  );

  const addedPaths = new Set();
  const sections = [];

  const make = (text, Icon, path) => ({ text, icon: I(Icon), bigIcon: B(Icon), path });
  const add = (items, item) => {
    if (!item) return;
    if (!addedPaths.has(item.path)) { items.push(item); addedPaths.add(item.path); }
  };

  // ── HOME ──
  // If the user has more than one role-specific dashboard, surface each as its
  // own sidebar item (e.g. "Reception Dashboard", "Lab Dashboard") so
  // nothing gets shadowed by the priority fallback at /dashboard.
  const roleDashboards = getRoleDashboards({ hasRole, hasAnyRole, enabledModules, isLabStaff });
  const homeItems = [];
  if (roleDashboards.length > 0) {
    roleDashboards.forEach((d) => {
      homeItems.push(make(d.label, Home, d.path));
      addedPaths.add(d.path);
    });
  } else {
    homeItems.push(make('Dashboard', Home, '/dashboard'));
    addedPaths.add('/dashboard');
  }
  sections.push({ label: '', items: homeItems });

  // ── OUTPATIENT ── (visible to receptionist + hospital/super admin)
  // Front-desk operations: dashboard, patients, appointments, packages, day-care
  // services, and reports. Admins see the same items so they can
  // manage OPD without needing a receptionist role. Dashboard lives here (not
  // only as a role-home tile) so multi-role users still see it in the sidebar.
  if (hasAnyRole('receptionist', 'hospital_admin', 'super_admin')) {
    const items = [];
    // Always show the reception home — the page itself hides OP-only widgets
    // when outpatient is disabled (patients / lab billing still useful).
    add(items, make('Dashboard', LayoutDashboard, '/dashboard/outpatient'));
    add(items, make('Patients', Users, '/dashboard/reception/patients'));
    if (enabledModules.ehr) {
      add(items, make('EHR / Patient Chart', FileText, '/dashboard/ehr'));
    }
    if (enabledModules.outpatient) {
      add(items, make('Appointments', Calendar, '/dashboard/reception/appointments'));
      add(items, make('Doctor Schedule', CalendarClock, '/dashboard/reception/doctor-availability'));
      add(items, make('Day Care', Stethoscope, '/dashboard/reception/procedures'));
      add(items, make('Reports', TrendingUp, '/dashboard/reception/reports'));
    }
    if (enabledModules.lab) {
      add(items, make('Lab Packages', Package, '/dashboard/reception/packages'));
      add(items, make('Lab Orders', TestTube, '/dashboard/reception/lab-orders'));
    }
    add(items, make('Certificates', FileCheck, '/dashboard/reception/certificates'));
    add(items, make('Day Book', BookOpen, '/dashboard/reception/day-book'));
    if (enabledModules.pharmacy) {
      add(items, make('H1 Report', Pill, '/dashboard/reception/h1-report'));
    }
    add(items, make('Expenses', Wallet, '/dashboard/reception/expenses'));
    if (items.length > 0) sections.push({ label: 'Outpatient', items });
  }

  if (hasRole('frontdesk') && !hasAnyRole('receptionist', 'hospital_admin', 'super_admin')) {
    const items = [];
    add(items, make('Certificates', FileCheck, '/dashboard/reception/certificates'));
    add(items, make('Day Book', BookOpen, '/dashboard/reception/day-book'));
    add(items, make('Expenses', Wallet, '/dashboard/reception/expenses'));
    if (items.length > 0) sections.push({ label: 'Front desk', items });
  }

  // ── BILLING ── always-on hub (ledger + GST / sales reports)
  if (hasAnyRole('receptionist', 'hospital_admin', 'super_admin', 'billing_admin')) {
    const items = [];
    if (hasAnyRole('hospital_admin', 'super_admin', 'billing_admin')) {
      add(items, make('Dashboard', LayoutDashboard, '/dashboard/billing/dashboard'));
    }
    add(items, make('Bills', Receipt, '/dashboard/billing'));
    add(items, make('Referrals', Share2, '/dashboard/billing/referrals'));
    if (hasRole('billing_admin') && !hasAnyRole('hospital_admin', 'super_admin', 'receptionist')) {
      add(items, make('Day Book', BookOpen, '/dashboard/reception/day-book'));
      add(items, make('Expenses', Wallet, '/dashboard/reception/expenses'));
    }
    if (hasAnyRole('hospital_admin', 'super_admin', 'billing_admin')) {
      add(items, make('Insurance', Shield, '/dashboard/billing/insurance'));
      add(items, make('Reports', BarChart3, '/dashboard/billing/reports'));
      add(items, make('Sales Summary', TrendingUp, '/dashboard/billing/sales-summary'));
      if (enabledModules.pharmacy) {
        add(items, make('Purchase Summary', Truck, '/dashboard/billing/purchase-summary'));
      }
      add(items, make('GST Reports', Percent, '/dashboard/billing/gst'));
      add(items, make('GST Returns', DownloadCloud, '/dashboard/billing/gst-export'));
    }
    if (hasAnyRole('hospital_admin', 'super_admin')) {
      add(items, make('Catch-up Bills', FileText, '/dashboard/catch-up'));
      add(items, make('Settlements', IndianRupee, '/dashboard/settlements'));
      add(items, make('Payer Schemes', CreditCard, '/dashboard/hospital-admin/payers'));
      add(items, make('Registration Fee', Receipt, '/dashboard/hospital-admin/billing'));
    }
    if (items.length > 0) sections.push({ label: 'Billing and Reports', items });
  }

  // ── CUSTOMISATIONS (reception staff only — admins get it under Administration) ──
  if (hasRole('receptionist') && !hasAnyRole('hospital_admin', 'super_admin')) {
    const items = [];
    add(items, make('Customisations', Printer, '/dashboard/print-settings'));
    if (items.length > 0) sections.push({ label: 'Settings', items });
  }

  // ── DOCTOR ──
  if (isDoctor && outpatientEnabled) {
    const items = [];
    add(items, make('Availability', CalendarClock, '/dashboard/availability'));
    if (enabledModules.ehr) {
      add(items, make('EHR', FileText, '/dashboard/ehr'));
    }
    add(items, make('Day Care', Stethoscope, '/dashboard/reception/procedures'));
    if (items.length > 0) sections.push({ label: 'Doctor', items });
  }

  // ── LAB (overview + queue for staff; catalog for lab admin / hospital admin) ──
  if (canAccessLabModule(roles) && labEnabled) {
    const items = [];
    add(items, make('Dashboard', LayoutDashboard, '/dashboard/lab'));
    add(items, make('Lab Queue', ClipboardList, '/dashboard/lab-home'));
    if (canAccessLabAdminDashboard(roles)) {
      add(items, make('Test Catalog', TestTube, '/dashboard/lab/tests'));
      add(items, make('Categories', Tags, '/dashboard/lab/categories'));
      add(items, make('Sample Types', Droplets, '/dashboard/lab/sample-types'));
      add(items, make('Packages', Package, '/dashboard/lab/packages'));
      add(items, make('Partner Labs', Building2, '/dashboard/lab/partners'));
    }
    if (items.length > 0) sections.push({ label: 'Laboratory', items });
  }

  // ── PHARMACY ── (flat routes — one sidebar item per screen)
  if (hasPharmacyAccess) {
    const ops = [];
    add(ops, hasPharmacyPerm('view_reports') && make('Dashboard', LayoutDashboard, '/dashboard/pharmacy'));
    add(ops, hasPharmacyPerm('create_sale') && make('Sales Counter', ShoppingCart, '/dashboard/pharmacy/sales-counter'));
    add(ops, hasPharmacyPerm('dispense_rx') && make('Pending Rx', Pill, '/dashboard/pharmacy/pending-rx'));
    add(ops, hasPharmacyPerm('dispense_rx') && make('Unmapped Medicines', Link2, '/dashboard/pharmacy/unmapped-medicines'));
    add(ops, hasPharmacyPerm('view_sales') && make('Sales History', Receipt, '/dashboard/pharmacy/sales'));
    add(ops, hasPharmacyPerm('view_sale_returns') && make('Sales Returns', RotateCcw, '/dashboard/pharmacy/sale-returns'));
    add(ops, hasPharmacyPerm('create_purchase') && make('New Purchase', Plus, '/dashboard/pharmacy/purchases/new'));
    add(ops, hasPharmacyPerm('view_purchases') && make('Purchases', Truck, '/dashboard/pharmacy/purchases'));
    add(ops, hasPharmacyPerm('view_purchase_returns') && make('Purchase Returns', Undo2, '/dashboard/pharmacy/purchase-returns'));
    add(ops, hasPharmacyPerm('view_supplier_payments') && make('Supplier Payments', IndianRupee, '/dashboard/pharmacy/supplier-payments'));
    add(ops, hasPharmacyPerm('view_transfers') && make('Stock Transfers', ArrowLeftRight, '/dashboard/pharmacy/transfers'));
    add(ops, hasPharmacyPerm('view_inventory') && make('Stock', Boxes, '/dashboard/pharmacy/inventory'));
    if (ops.length > 0) sections.push({ label: 'Pharmacy', items: ops });

    const setup = [];
    add(setup, hasPharmacyPerm('manage_medicines') && make('Medicines', BookOpen, '/dashboard/pharmacy/medicines'));
    add(setup, hasPharmacyPerm('manage_medicines') && make('Packages', Package, '/dashboard/pharmacy/packages'));
    add(setup, hasPharmacyPerm('manage_suppliers') && make('Suppliers', Warehouse, '/dashboard/pharmacy/suppliers'));
    add(setup, hasPharmacyPerm('manage_categories') && make('Categories', Tags, '/dashboard/pharmacy/masters/categories'));
    add(setup, hasPharmacyPerm('manage_companies') && make('Companies', Building2, '/dashboard/pharmacy/masters/companies'));
    add(setup, hasPharmacyPerm('manage_salts') && make('Salts', Layers, '/dashboard/pharmacy/masters/salts'));
    add(setup, hasPharmacyPerm('manage_hsn_tax') && make('Tax / HSN', Percent, '/dashboard/pharmacy/masters/hsn'));
    add(setup, hasPharmacyPerm('manage_racks') && make('Racks', LayoutGrid, '/dashboard/pharmacy/masters/racks'));
    add(setup, hasPharmacyPerm('manage_uoms') && make('Units of Measure', Ruler, '/dashboard/pharmacy/masters/uoms'));
    add(setup, hasPharmacyPerm('manage_stores') && make('Stores', Store, '/dashboard/pharmacy/masters/stores'));
    add(setup, hasPharmacyPerm('set_rates') && make('Setup', Settings2, '/dashboard/pharmacy/setup'));
    add(setup, hasPharmacyPerm('view_reports') && make('Reports', BarChart3, '/dashboard/pharmacy/reports'));
    if (setup.length > 0) sections.push({ label: 'Pharmacy Setup', items: setup });
  }

  // ── EHR (non-doctor clinical / admin roles; doctors get it under Doctor section) ──
  if (hasAnyRole('hospital_admin', 'super_admin', 'nurse', 'frontdesk', 'inpatient_admin', 'billing_admin') && !hasRole('doctor') && enabledModules.ehr) {
    const items = [];
    add(items, make('EHR', FileText, '/dashboard/ehr'));
    if (items.length > 0) sections.push({ label: 'Health Records', items });
  }

  // ── INPATIENT ──
  if (enabledModules.inpatient && hasAnyRole('hospital_admin', 'super_admin', 'inpatient_admin', 'billing_admin', 'receptionist', 'frontdesk', 'nurse', 'doctor')) {
    const items = [];
    add(items, make('Ward Overview', LayoutDashboard, '/dashboard/inpatient'));
    add(items, make('Active Admissions', BedDouble, '/dashboard/inpatient/admissions'));
    add(items, make('ER Triage Queue', Activity, '/dashboard/inpatient/triage'));
    if (hasAnyRole('hospital_admin', 'super_admin', 'inpatient_admin', 'billing_admin', 'receptionist', 'frontdesk')) {
      add(items, make('Discharge & Exit', FileCheck, '/dashboard/inpatient/discharge'));
    } else if (hasAnyRole('doctor')) {
      add(items, make('Discharge Summary', FileText, '/dashboard/inpatient/discharge'));
    }
    if (hasAnyRole('hospital_admin', 'super_admin', 'inpatient_admin', 'doctor', 'billing_admin', 'receptionist', 'frontdesk')) {
      add(items, make('Discharge History', FileText, '/dashboard/inpatient/discharge-history'));
    }
    if (hasAnyRole('hospital_admin', 'super_admin', 'inpatient_admin', 'doctor')) {
      add(items, make('OT Schedule', Scissors, '/dashboard/inpatient/ot'));
    }
    if (hasAnyRole('hospital_admin', 'super_admin', 'inpatient_admin', 'billing_admin')) {
      add(items, make('Pre-Authorisations', FileCheck, '/dashboard/inpatient/preauth'));
    }
    if (hasAnyRole('hospital_admin', 'super_admin', 'inpatient_admin', 'receptionist', 'frontdesk')) {
      add(items, make('Reservations', CalendarDays, '/dashboard/inpatient/reservations'));
    }
    if (hasAnyRole('hospital_admin', 'super_admin', 'inpatient_admin', 'doctor', 'nurse', 'receptionist', 'frontdesk')) {
      add(items, make('Duty Roster', CalendarRange, '/dashboard/inpatient/duty-roster'));
    }
    if (hasAnyRole('hospital_admin', 'super_admin', 'inpatient_admin', 'nurse')) {
      add(items, make('Housekeeping', Sparkles, '/dashboard/inpatient/housekeeping'));
    }
    if (hasAnyRole('hospital_admin', 'super_admin', 'inpatient_admin', 'doctor')) {
      add(items, make('Quality Reports', RotateCcw, '/dashboard/inpatient/quality'));
    }
    if (hasAnyRole('hospital_admin', 'super_admin', 'inpatient_admin', 'receptionist', 'frontdesk')) {
      add(items, make('Room Management', Building2, '/dashboard/inpatient/rooms'));
    }
    if (hasAnyRole('hospital_admin', 'super_admin', 'billing_admin', 'receptionist', 'frontdesk')) {
      add(items, make('Billing Setup', Package, '/dashboard/inpatient/billing-setup'));
    }
    if (hasAnyRole('hospital_admin', 'super_admin', 'inpatient_admin')) {
      add(items, make('Discharge Summary Template', FileText, '/dashboard/inpatient/discharge-summary-template'));
    }
    if (hasAnyRole('hospital_admin', 'super_admin', 'inpatient_admin', 'doctor')) {
      add(items, make('Procedures', Scissors, '/dashboard/inpatient/procedures'));
    }
    if (items.length > 0) sections.push({ label: 'Inpatient', items });
  }

  // ── PHYSIOTHERAPY ──
  // Keep with other clinical modules (not after Canteen/Admin).
  if (enabledModules.physiotherapy && hasAnyRole(
    'hospital_admin', 'super_admin', 'receptionist', 'frontdesk',
    'physiotherapist', 'billing_admin',
  )) {
    const items = [];
    add(items, make('Dashboard', LayoutDashboard, '/dashboard/physiotherapy/dashboard'));
    add(items, make("Today's Board", Activity, '/dashboard/physiotherapy/today'));
    add(items, make('Appointments', Calendar, '/dashboard/physiotherapy/appointments'));
    add(items, make('Packages', Package, '/dashboard/physiotherapy/packages'));
    const showPhysioCatalog = permState.loaded
      ? hasPhysioPerm('manage_catalog')
      : hasAnyRole('hospital_admin', 'super_admin');
    if (showPhysioCatalog) {
      add(items, make('Catalog', BookOpen, '/dashboard/physiotherapy/catalog'));
    }
    add(items, make('Therapists', Users, '/dashboard/physiotherapy/therapists'));
    const showPhysioReports = permState.loaded
      ? hasPhysioPerm('view_physio_reports')
      : hasAnyRole('hospital_admin', 'super_admin', 'billing_admin');
    if (showPhysioReports) {
      add(items, make('Reports', BarChart3, '/dashboard/physiotherapy/reports'));
    }
    if (items.length > 0) sections.push({ label: 'Physiotherapy', items });
  }

  // ── FERTILITY (ART) ──
  if (enabledModules.art && hasAnyRole(
    'hospital_admin', 'super_admin', 'billing_admin',
    'art_frontdesk', 'art_clinician', 'art_embryologist', 'art_counsellor', 'art_bank_officer',
  )) {
    const items = [];
    add(items, make('Today', Activity, '/dashboard/art/board'));
    add(items, make('Cases', Users, '/dashboard/art/cases'));
    if (hasAnyRole('hospital_admin', 'super_admin', 'billing_admin')) {
      add(items, make('Prices', BookOpen, '/dashboard/art/catalog'));
    }
    add(items, make('Donor bank', Heart, '/dashboard/art/bank'));
    if (hasAnyRole('hospital_admin', 'super_admin', 'art_embryologist', 'art_bank_officer')) {
      add(items, make('Cryo storage', Boxes, '/dashboard/art/cryo'));
    }
    if (hasAnyRole('hospital_admin', 'super_admin')) {
      add(items, make('Registers', ClipboardList, '/dashboard/art/registers'));
    }
    if (hasAnyRole('hospital_admin', 'super_admin', 'billing_admin', 'art_clinician', 'art_embryologist', 'art_bank_officer')) {
      add(items, make('Results', BarChart3, '/dashboard/art/reports'));
    }
    if (hasAnyRole('hospital_admin', 'super_admin')) {
      add(items, make('Clinic setup', Building2, '/dashboard/art/setup'));
    }
    if (items.length > 0) sections.push({ label: 'Fertility', items });
  }

  // ── CANTEEN (available whenever inpatient is enabled) ──
  if (enabledModules.inpatient && (
    hasAnyRole(...CANTEEN_ROLE_NAMES, 'nurse', 'doctor', 'receptionist', 'inpatient_admin')
  )) {
    const items = [];
    if (hasAnyRole('canteen_admin', 'canteen_sales', 'hospital_admin', 'super_admin')) {
      add(items, make('Dashboard', LayoutDashboard, '/dashboard/canteen'));
    }
    // IP ward food queue — primary for canteen_sales kitchen staff
    if (hasAnyRole('canteen_admin', 'canteen_sales', 'hospital_admin', 'super_admin')) {
      add(items, make('IP Food Orders', UtensilsCrossed, '/dashboard/canteen/orders'));
    }
    // POS: canteen admin + sales
    if (hasAnyRole('canteen_admin', 'canteen_sales', 'hospital_admin', 'super_admin')) {
      add(items, make('Sales Counter', UtensilsCrossed, '/dashboard/canteen/pos'));
      add(items, make('Sales History', UtensilsCrossed, '/dashboard/canteen/sales'));
    }
    // Catalog: canteen admin
    if (hasAnyRole('canteen_admin', 'hospital_admin', 'super_admin')) {
      add(items, make('Canteen Catalog', UtensilsCrossed, '/dashboard/canteen/catalog'));
    }
    // IP food ordering: clinical / reception — not canteen staff
    if (hasAnyRole('nurse', 'doctor', 'receptionist', 'inpatient_admin', 'hospital_admin', 'super_admin')) {
      add(items, make('Order Food', UtensilsCrossed, '/dashboard/canteen/order'));
    }
    if (items.length > 0) sections.push({ label: 'Canteen', items });
  }

  // ── ADMINISTRATION ── people, hospital identity, onboarding
  if (hasAnyRole('super_admin', 'hospital_admin')) {
    const admin = [];
    add(admin, make('Users', Users, '/dashboard/admin/users'));
    add(admin, make('Roles & Permissions', Shield, '/dashboard/admin/roles'));
    add(admin, make('Doctor Profiles', UserCheck, '/dashboard/hospital-admin/doctors'));
    add(admin, make('Hospital Info', Building2, '/dashboard/hospital-admin/info'));
    add(admin, make('Appearance', PanelTop, '/dashboard/hospital-admin/appearance'));
    add(admin, make('WhatsApp', MessageCircle, '/dashboard/admin/whatsapp'));
    add(admin, make('Customisations', Printer, '/dashboard/print-settings'));
    add(admin, make('Guided Setup', ClipboardList, '/dashboard/setup'));
    if (admin.length > 0) sections.push({ label: 'Administration', items: admin });

    const system = [];
    add(system, make('License', Shield, '/dashboard/license'));
    if (hasRole('super_admin')) {
      add(system, make('Modules', Settings, '/dashboard/admin/modules'));
      add(system, make('Module Settings', Settings2, '/dashboard/admin/module-settings'));
    }
    add(system, make('Database', Database, '/dashboard/backup'));
    add(system, make('Software Update', DownloadCloud, '/dashboard/software-update'));
    add(system, make('Audit Logs', ScrollText, '/dashboard/audit'));
    if (system.length > 0) sections.push({ label: 'System', items: system });
  }

  // ── NURSE ──
  if (hasRole('nurse') && !hasAnyRole('receptionist', 'doctor', 'hospital_admin', 'super_admin')) {
    const items = [];
    add(items, make('Patients', Users, '/dashboard/patients'));
    if (items.length > 0) sections.push({ label: 'Nursing', items });
  }

  return { sections };
}

/**
 * Returns the role-specific dashboards a user is entitled to, in priority order.
 * Mirrors the legacy HomeDashboard switch in Dashboard.js so the sidebar and
 * the /dashboard fallback agree on what counts as a "dashboard".
 */
export function getRoleDashboards({ hasRole, hasAnyRole, enabledModules, isLabStaff = false }) {
  const out = [];
  if (hasRole('super_admin')) {
    out.push({ key: 'super_admin', label: 'Admin Dashboard', path: '/dashboard/admin-home' });
  }
  if (hasRole('hospital_admin') && !hasRole('super_admin')) {
    out.push({ key: 'hospital_admin', label: 'Admin Dashboard', path: '/dashboard/hospital-admin-home' });
  }
  if (hasRole('doctor')) {
    out.push({ key: 'doctor', label: 'Doctor Dashboard', path: '/dashboard/doctor-home' });
  }
  if (isLabStaff || (hasAnyRole('lab_admin', 'lab_technician') && enabledModules.lab)) {
    out.push({ key: 'lab', label: 'Lab Dashboard', path: '/dashboard/lab' });
  }
  // Reception home lives under the Outpatient nav section (/dashboard/outpatient),
  // not as a role-home tile — so multi-role users still see it in the sidebar
  // even when Admin/Doctor priority wins at /dashboard. OP widgets on that page
  // are gated by enabledModules.outpatient; do not fall back to Lab Tech.
  if (hasRole('nurse')) {
    out.push({ key: 'nurse', label: 'Nurse Dashboard', path: '/dashboard/nurse-home' });
  }
  if (enabledModules.inpatient && hasAnyRole('canteen_admin', 'canteen_sales')) {
    out.push({ key: 'canteen', label: 'Canteen', path: '/dashboard/canteen' });
  }
  if (enabledModules.physiotherapy && hasRole('physiotherapist')) {
    out.push({ key: 'physiotherapy', label: 'Physio Board', path: '/dashboard/physiotherapy/today' });
  }
  if (enabledModules.art && hasAnyRole('art_frontdesk', 'art_clinician', 'art_embryologist', 'art_counsellor', 'art_bank_officer')) {
    out.push({ key: 'art', label: 'Fertility today', path: '/dashboard/art/board' });
  }
  return out;
}
