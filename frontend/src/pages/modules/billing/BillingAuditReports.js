import React from 'react';
import { Loader2 } from 'lucide-react';
import { Card, CardContent, CardHeader, CardTitle } from '../../../components/ui/card';
import { Input } from '../../../components/ui/input';
import { Label } from '../../../components/ui/label';
import { Select, SelectContent, SelectItem, SelectTrigger, SelectValue } from '../../../components/ui/select';
import { MoneyTable, formatInr } from './BillingReportControls';

/**
 * Billing audit reports (backend: app/routes/billing_audit_reports.py).
 * ReportsPage merges these into its catalog; this file owns their extra
 * filters, tables, CSV columns and export paths.
 */

const SCOPED = [
  'all', 'opd', 'lab', 'inpatient', 'pharmacy', 'pharmacy_ip', 'day_care', 'physiotherapy', 'canteen', 'catch_up',
];

export const AUDIT_REPORT_CATALOG = [
  { id: 'receivables-aging', label: 'Receivables aging', modules: SCOPED, scopesModule: true, uses: ['patient'], audit: true, hint: 'Patient-wise dues by invoice age (0-30 / 31-60 / 61-90 / 90+ days) as of the chosen date. Inpatient dues are the patient share after deposits.' },
  { id: 'cashier-collection', label: 'Collection by cashier', modules: SCOPED, scopesModule: true, uses: ['period'], audit: true, hint: 'Receipts and refunds per user per day by payment mode, including inpatient deposits. Optional shift window. Pharmacy return payouts are included here but not in Daily collection.' },
  { id: 'refund-register', label: 'Refund register', modules: SCOPED, scopesModule: true, uses: ['period', 'patient'], audit: true, hint: 'Every refund across modules: bill refunds, deposit refunds and pharmacy return payouts' },
  { id: 'discount-register', label: 'Discount register', modules: SCOPED, scopesModule: true, uses: ['period', 'patient'], audit: true, hint: 'Discounts and concessions per bill. "Given by" is the user recorded on the bill; no approver is recorded.' },
  { id: 'bill-changes', label: 'Cancelled & edited bills', modules: SCOPED, scopesModule: true, uses: ['period'], audit: true, hint: 'Cancelled, voided and edited bills and credit notes, with who, when and why (from the bill rows and the audit log)' },
  { id: 'revenue-by-service', label: 'Revenue by service', modules: SCOPED, scopesModule: true, uses: ['period'], audit: true, hint: 'Billed revenue by service, category, department (doctor specialization) or module, plus surgery packages' },
];

const BASE = '/api/hospital/billing/reports';

export const AUDIT_PATHS = Object.fromEntries(AUDIT_REPORT_CATALOG.map((r) => [r.id, `${BASE}/${r.id}`]));

/** Audit reports that take patient_id on the API. */
export const AUDIT_PATIENT_API = ['receivables-aging', 'refund-register', 'discount-register'];

export function isAuditReport(kind) {
  return Object.prototype.hasOwnProperty.call(AUDIT_PATHS, kind);
}

export function auditExportPaths(kind) {
  if (!isAuditReport(kind)) return { pdf: null, xlsx: null };
  return { pdf: `${AUDIT_PATHS[kind]}.pdf`, xlsx: `${AUDIT_PATHS[kind]}.xlsx` };
}

/** Extra query params for the audit report's own filters. */
export function auditExtraParams(kind, f = {}) {
  const p = {};
  if (kind === 'receivables-aging' && f.as_of) p.as_of = f.as_of;
  if (kind === 'cashier-collection') {
    if (f.time_from) p.time_from = f.time_from;
    if (f.time_to) p.time_to = f.time_to;
  }
  if (kind === 'refund-register' && f.mode) p.mode = f.mode;
  if (kind === 'discount-register' && f.min_pct !== undefined && f.min_pct !== '') p.min_pct = Number(f.min_pct);
  if (kind === 'bill-changes' && f.event) p.event = f.event;
  if (kind === 'revenue-by-service' && f.group_by) p.group_by = f.group_by;
  return p;
}

const EVENT_OPTIONS = [
  ['cancelled', 'Cancelled'], ['voided', 'Voided'], ['edited', 'Edited'], ['discount', 'Discount applied'],
  ['tax', 'Tax changed'], ['credit_note', 'Credit note'], ['deleted', 'Deleted'],
];
const MODE_OPTIONS = [['cash', 'Cash'], ['upi', 'UPI'], ['card', 'Card'], ['other', 'Other']];
const GROUP_OPTIONS = [['service', 'Service'], ['category', 'Category'], ['department', 'Department'], ['module', 'Module']];

function SmallSelect({ label, value, onChange, options, allLabel }) {
  return (
    <div className="shrink-0">
      <Label className="text-xs text-gray-500">{label}</Label>
      <Select value={value || 'all'} onValueChange={(v) => onChange(v === 'all' ? '' : v)}>
        <SelectTrigger className="h-9 w-[150px]"><SelectValue placeholder={allLabel} /></SelectTrigger>
        <SelectContent>
          {allLabel && <SelectItem value="all">{allLabel}</SelectItem>}
          {options.map(([v, l]) => <SelectItem key={v} value={v}>{l}</SelectItem>)}
        </SelectContent>
      </Select>
    </div>
  );
}

export function AuditExtraFilters({ kind, value = {}, onChange }) {
  const set = (k, v) => onChange({ ...value, [k]: v });
  if (kind === 'receivables-aging') {
    return (
      <div className="shrink-0">
        <Label className="text-xs text-gray-500">As of</Label>
        <Input type="date" value={value.as_of || ''} onChange={(e) => set('as_of', e.target.value)} className="w-[150px] h-9" />
      </div>
    );
  }
  if (kind === 'cashier-collection') {
    return (
      <>
        <div className="shrink-0">
          <Label className="text-xs text-gray-500">Shift from</Label>
          <Input type="time" value={value.time_from || ''} onChange={(e) => set('time_from', e.target.value)} className="w-[120px] h-9" />
        </div>
        <div className="shrink-0">
          <Label className="text-xs text-gray-500">Shift to</Label>
          <Input type="time" value={value.time_to || ''} onChange={(e) => set('time_to', e.target.value)} className="w-[120px] h-9" />
        </div>
      </>
    );
  }
  if (kind === 'refund-register') {
    return <SmallSelect label="Mode" value={value.mode} onChange={(v) => set('mode', v)} options={MODE_OPTIONS} allLabel="All modes" />;
  }
  if (kind === 'discount-register') {
    return (
      <div className="shrink-0">
        <Label className="text-xs text-gray-500">Min discount %</Label>
        <Input
          type="number" min="0" max="100" step="1" value={value.min_pct ?? ''}
          onChange={(e) => set('min_pct', e.target.value)} className="w-[110px] h-9" placeholder="Any"
        />
      </div>
    );
  }
  if (kind === 'bill-changes') {
    return <SmallSelect label="Event" value={value.event} onChange={(v) => set('event', v)} options={EVENT_OPTIONS} allLabel="All events" />;
  }
  if (kind === 'revenue-by-service') {
    return <SmallSelect label="Group by" value={value.group_by || 'service'} onChange={(v) => set('group_by', v || 'service')} options={GROUP_OPTIONS} />;
  }
  return null;
}

const money = (key, label) => ({ key, label, align: 'right', money: true });
const num = (key, label) => ({ key, label, align: 'right' });
const text = (key, label) => ({ key, label, emptyDash: true });

const AGING_COLS = [
  text('patient_name', 'Patient'), text('patient_code', 'MRN / ID'), text('phone', 'Phone'),
  num('invoices', 'Invoices'), text('oldest_invoice_date', 'Oldest'), text('oldest_invoice_number', 'Oldest no.'),
  money('b_0_30', '0-30'), money('b_31_60', '31-60'), money('b_61_90', '61-90'), money('b_90_plus', '90+'),
  money('total', 'Total'),
];
const MODE_COLS = [money('cash', 'Cash'), money('upi', 'UPI'), money('card', 'Card'), money('other', 'Other'),
  money('collected', 'Collected'), money('refunds', 'Refunds'), money('net', 'Net')];
const CASHIER_DAY_COLS = [text('date', 'Date'), text('user_name', 'User'), num('receipts', 'Receipts'), ...MODE_COLS];
const CASHIER_USER_COLS = [text('user_name', 'User'), num('receipts', 'Receipts'), ...MODE_COLS];
const REFUND_COLS = [
  text('date', 'Date'), text('module_label', 'Module'), text('receipt_number', 'Refund no.'),
  text('bill_number', 'Bill / receipt'), text('patient_name', 'Patient'), money('amount', 'Amount'),
  text('mode', 'Mode'), text('user_name', 'By'), text('reason', 'Reason'),
];
const DISCOUNT_COLS = [
  text('date', 'Date'), text('module_label', 'Module'), text('number', 'Bill no.'), text('patient_name', 'Patient'),
  money('gross', 'Gross'), money('discount', 'Discount'), { key: 'discount_pct', label: 'Disc %', align: 'right' },
  money('net', 'Net'), text('user_name', 'Given by'), text('approved_by', 'Approved by'), text('reason', 'Reason'),
];
const DISCOUNT_GROUP_COLS = [
  text('label', 'Name'), num('count', 'Bills'), money('gross', 'Gross'), money('discount', 'Discount'),
  { key: 'discount_pct', label: 'Disc %', align: 'right' },
];
const CHANGE_COLS = [
  text('at', 'When'), text('event_label', 'Event'), text('module_label', 'Module'), text('number', 'Bill no.'),
  text('bill_date', 'Bill date'), text('patient_name', 'Patient'), { ...money('previous_amount', 'Previous'), emptyDash: true },
  money('amount', 'Amount'), text('user_name', 'By'), text('reason', 'Reason'),
];
const REV_MONEY = [num('bills', 'Bills'), num('qty', 'Qty'), money('gross', 'Gross'), money('discount', 'Discount'), money('net', 'Net')];
const REV_COLS = {
  service: [text('service', 'Service'), text('category', 'Category'), text('module_label', 'Module'), text('department', 'Department'), ...REV_MONEY],
  category: [text('category', 'Category'), ...REV_MONEY],
  department: [text('department', 'Department'), ...REV_MONEY],
  module: [text('module_label', 'Module'), ...REV_MONEY],
};
const PACKAGE_COLS = [
  text('package_name', 'Package'), text('package_code', 'Code'), num('admissions', 'Admissions'),
  money('base_price', 'Base price'), money('agreed_total', 'Agreed total'), money('average_price', 'Average'),
];

const withUserLabel = (rows) => (rows || []).map((r) => ({ ...r, approved_by: r.approved_by || 'Not recorded' }));

/** CSV header + lines for the main table of each audit report. */
export function auditCsv(kind, data) {
  const pick = (cols, rows) => ({
    header: cols.map((c) => c.label),
    lines: (rows || []).map((r) => cols.map((c) => r[c.key])),
  });
  if (kind === 'receivables-aging') return pick(AGING_COLS, data.rows);
  if (kind === 'cashier-collection') return pick(CASHIER_DAY_COLS, data.rows);
  if (kind === 'refund-register') return pick(REFUND_COLS, data.rows);
  if (kind === 'discount-register') return pick(DISCOUNT_COLS, withUserLabel(data.rows));
  if (kind === 'bill-changes') return pick(CHANGE_COLS, data.rows);
  if (kind === 'revenue-by-service') return pick(REV_COLS[data.group_by] || REV_COLS.service, data.rows);
  return { header: [], lines: [] };
}

function Kpis({ items }) {
  return (
    <div className="grid grid-cols-2 md:grid-cols-4 lg:grid-cols-6 gap-3">
      {items.map(([label, val]) => (
        <Card key={label}>
          <CardContent className="pt-4 pb-3">
            <div className="text-xs text-gray-500">{label}</div>
            <div className="text-lg font-semibold">{val ?? 0}</div>
          </CardContent>
        </Card>
      ))}
    </div>
  );
}

function TableCard({ title, hint, loading, children }) {
  return (
    <Card>
      <CardHeader>
        <CardTitle className="text-base">{title}</CardTitle>
        {hint && <p className="text-xs font-normal text-gray-500 mt-1">{hint}</p>}
      </CardHeader>
      <CardContent>
        {loading ? <Loader2 className="h-5 w-5 animate-spin text-gray-400" /> : children}
      </CardContent>
    </Card>
  );
}

const keyed = (rows, fn) => (rows || []).map((r, i) => ({ ...r, _key: fn(r, i) }));

export function AuditReportView({ kind, data, loading }) {
  if (!isAuditReport(kind)) return null;
  const d = data || {};
  const t = d.totals || {};

  if (kind === 'receivables-aging') {
    return (
      <>
        <Kpis items={[
          ['Patients', t.patients], ['0-30 days', formatInr(t.b_0_30)], ['31-60 days', formatInr(t.b_31_60)],
          ['61-90 days', formatInr(t.b_61_90)], ['90+ days', formatInr(t.b_90_plus)], ['Total due', formatInr(t.total)],
        ]} />
        <TableCard title={`Patient-wise outstanding${d.as_of ? ` as of ${d.as_of}` : ''}`} loading={loading}>
          <MoneyTable columns={AGING_COLS} rows={keyed(d.rows, (r, i) => `${r.patient_id || r.patient_name}-${i}`)} totals={t} />
        </TableCard>
        <TableCard title="Unpaid invoices" loading={loading}>
          <MoneyTable
            columns={[text('date', 'Date'), text('number', 'Number'), text('module_label', 'Module'), text('patient_name', 'Patient'),
              num('age_days', 'Age (days)'), money('billed', 'Billed'), money('outstanding', 'Outstanding')]}
            rows={keyed(d.invoices, (r, i) => `${r.number}-${i}`)}
            totals={{ outstanding: t.total }}
          />
        </TableCard>
      </>
    );
  }

  if (kind === 'cashier-collection') {
    return (
      <>
        <Kpis items={[
          ['Cash', formatInr(t.cash)], ['UPI', formatInr(t.upi)], ['Card', formatInr(t.card)],
          ['Other', formatInr(t.other)], ['Refunds', formatInr(t.refunds)], ['Net', formatInr(t.net)],
        ]} />
        <TableCard title="By user" loading={loading}>
          <MoneyTable columns={CASHIER_USER_COLS} rows={keyed(d.by_user, (r) => `u${r.user_id}`)} totals={t} />
        </TableCard>
        <TableCard title="By user and day" loading={loading}>
          <MoneyTable columns={CASHIER_DAY_COLS} rows={keyed(d.rows, (r) => `${r.date}-${r.user_id}`)} totals={t} />
        </TableCard>
      </>
    );
  }

  if (kind === 'refund-register') {
    return (
      <>
        <div className="grid grid-cols-1 md:grid-cols-2 gap-4">
          <TableCard title="By module" loading={loading}>
            <MoneyTable columns={[text('module_label', 'Module'), num('count', 'Refunds'), money('amount', 'Amount')]}
              rows={keyed(d.by_module, (r) => r.module)} totals={t} />
          </TableCard>
          <TableCard title="By mode" loading={loading}>
            <MoneyTable columns={[text('mode', 'Mode'), num('count', 'Refunds'), money('amount', 'Amount')]}
              rows={keyed(d.by_mode, (r) => r.mode)} totals={t} />
          </TableCard>
        </div>
        <TableCard title="Refunds" loading={loading}>
          <MoneyTable columns={REFUND_COLS} rows={keyed(d.rows, (r, i) => `${r.receipt_number}-${i}`)} totals={{ amount: t.amount }} />
        </TableCard>
      </>
    );
  }

  if (kind === 'discount-register') {
    return (
      <>
        <Kpis items={[
          ['Bills', t.count], ['Gross', formatInr(t.gross)], ['Discount', formatInr(t.discount)],
          ['Avg discount %', `${Number(t.discount_pct || 0).toFixed(2)}%`],
        ]} />
        <div className="grid grid-cols-1 md:grid-cols-2 gap-4">
          <TableCard title="By user" loading={loading}>
            <MoneyTable columns={DISCOUNT_GROUP_COLS} rows={keyed(d.by_user, (r) => `u${r.key}`)} />
          </TableCard>
          <TableCard title="By module" loading={loading}>
            <MoneyTable columns={DISCOUNT_GROUP_COLS} rows={keyed(d.by_module, (r) => `m${r.key}`)} />
          </TableCard>
        </div>
        <TableCard title="Discounted bills" loading={loading}>
          <MoneyTable columns={DISCOUNT_COLS} rows={keyed(withUserLabel(d.rows), (r, i) => `${r.number}-${i}`)} totals={t} />
        </TableCard>
      </>
    );
  }

  if (kind === 'bill-changes') {
    return (
      <>
        <TableCard title="By event" loading={loading}>
          <MoneyTable columns={[text('event_label', 'Event'), num('count', 'Count'), money('amount', 'Amount')]}
            rows={keyed(d.by_event, (r) => r.event)} totals={t} />
        </TableCard>
        <TableCard title="Bill changes" loading={loading}>
          <MoneyTable columns={CHANGE_COLS} rows={keyed(d.rows, (r, i) => `${r.event}-${r.number}-${i}`)} />
        </TableCard>
      </>
    );
  }

  if (kind === 'revenue-by-service') {
    const group = d.group_by || 'service';
    const label = GROUP_OPTIONS.find(([v]) => v === group)?.[1] || 'Service';
    return (
      <>
        <Kpis items={[
          ['Bills', t.bills], ['Gross', formatInr(t.gross)], ['Discount', formatInr(t.discount)], ['Net', formatInr(t.net)],
        ]} />
        <TableCard title={`Revenue by ${label.toLowerCase()}`} loading={loading}>
          <MoneyTable columns={REV_COLS[group] || REV_COLS.service}
            rows={keyed(d.rows, (r, i) => `${group}-${i}`)} totals={{ gross: t.gross, discount: t.discount, net: t.net }} />
        </TableCard>
        <TableCard title="Surgery packages" hint="Packages applied to admissions in the period (agreed price)" loading={loading}>
          <MoneyTable columns={PACKAGE_COLS} rows={keyed(d.packages, (r) => `p${r.package_id}`)} />
        </TableCard>
      </>
    );
  }
  return null;
}
