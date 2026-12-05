import React from 'react';
import axios from 'axios';
import { Card, CardContent, CardHeader, CardTitle } from '../../../components/ui/card';
import { Input } from '../../../components/ui/input';
import { Label } from '../../../components/ui/label';
import { Select, SelectContent, SelectItem, SelectTrigger, SelectValue } from '../../../components/ui/select';
import { Loader2 } from 'lucide-react';
import { MoneyTable, formatInr } from './BillingReportControls';

/**
 * Finance reports for the Billing → Reports page (claims, deposits, doctor
 * payouts, day book, P&L, Tally export). Backed by
 * backend/app/routes/billing_finance_reports.py.
 */
const BASE = '/api/hospital/billing/reports';

export const FINANCE_REPORTS = [
  { id: 'insurance-claims', label: 'Insurance / TPA claims', modules: ['all', 'inpatient'], requires: 'inpatient', uses: ['period'], hint: 'Claims by status and insurer — claimed, approved, settled, outstanding and pending age' },
  { id: 'deposit-register', label: 'Advance / deposit register', modules: ['all', 'inpatient'], requires: 'inpatient', uses: ['period'], hint: 'Deposits received, refunded, applied to the final bill and unutilised, per admission' },
  { id: 'doctor-payouts', label: 'Doctor payouts (computed)', modules: ['all', 'opd', 'inpatient'], uses: ['period', 'finance'], hint: 'Consult, IP visit and OT fees x share %. Computed from billed fees — not a record of payments made' },
  { id: 'day-book', label: 'Day book / cash book', modules: ['all'], uses: ['period', 'finance'], hint: 'Receipts (all tills, by mode) and payments (expenses, supplier payments, settlements, commissions) with opening and closing cash' },
  { id: 'profit-loss', label: 'Profit & loss', modules: ['all'], uses: ['period'], hint: 'Revenue net of GST and returns, pharmacy COGS, expenses — compared with the previous month and the same period last year' },
  { id: 'tally-export', label: 'Tally export', modules: ['all'], uses: ['period', 'finance'], hint: 'Tally Prime XML of sales, receipts and purchases. Use Export → Tally XML to download' },
];

export const FINANCE_PATHS = Object.fromEntries(FINANCE_REPORTS.map((r) => [r.id, `${BASE}/${r.id}`]));

export const FINANCE_EXPORTS = {
  'insurance-claims': { xlsx: `${BASE}/insurance-claims.xlsx`, pdf: `${BASE}/insurance-claims.pdf` },
  'deposit-register': { xlsx: `${BASE}/deposit-register.xlsx`, pdf: `${BASE}/deposit-register.pdf` },
  'doctor-payouts': { xlsx: `${BASE}/doctor-payouts.xlsx`, pdf: `${BASE}/doctor-payouts.pdf` },
  'day-book': { xlsx: `${BASE}/day-book.xlsx`, pdf: `${BASE}/day-book.pdf` },
  'profit-loss': { xlsx: `${BASE}/profit-loss.xlsx`, pdf: `${BASE}/profit-loss.pdf` },
  'tally-export': { xml: `${BASE}/tally-export.xml` },
};

export const FINANCE_DEFAULT_PARAMS = {
  share_pct: '100',
  opening_balance: '0',
  granularity: 'daily',
  include: 'sales,receipts,purchases',
  include_masters: 'false',
  company: '',
};

/** Query params the selected finance report needs from the extra filter bar. */
export function financeParamsFor(kind, fp) {
  if (kind === 'doctor-payouts') return { share_pct: Number(fp.share_pct || 100) };
  if (kind === 'day-book') return { opening_balance: Number(fp.opening_balance || 0) };
  if (kind === 'tally-export') {
    const p = { granularity: fp.granularity, include: fp.include, include_masters: fp.include_masters };
    if ((fp.company || '').trim()) p.company = fp.company.trim();
    return p;
  }
  return {};
}

/** Download a file export (xlsx / xml) as a blob — same pattern as the sales register Excel export. */
export async function downloadFinanceFile(url, params, filename) {
  try {
    const res = await axios.get(url, { params, responseType: 'blob' });
    const href = URL.createObjectURL(res.data);
    const a = document.createElement('a');
    a.href = href;
    a.download = filename;
    a.click();
    URL.revokeObjectURL(href);
  } catch (err) {
    console.error(err);
    alert('Could not download the export');
  }
}

/** Rows for the page's CSV export. Returns [header, lines] or null when not a finance report. */
export function financeCsv(kind, data) {
  if (!data) return null;
  if (kind === 'insurance-claims') {
    return [
      ['Admission', 'Patient', 'Insurer', 'TPA', 'Claim ref', 'Status', 'Submitted', 'Claimed', 'Approved', 'Billed to payer', 'Settled', 'Outstanding', 'Age (days)', 'Settlement'],
      (data.rows || []).map((r) => [r.admission_number, r.patient_name, r.insurer, r.tpa, r.claim_reference, r.claim_status, r.claim_submitted_at, r.claimed, r.approved, r.billed_to_payer, r.settled, r.outstanding, r.pending_age_days ?? '', r.settlement_status]),
    ];
  }
  if (kind === 'deposit-register') {
    return [
      ['Admission', 'Patient', 'Admission status', 'Received (period)', 'Refunded (period)', 'Received (total)', 'Refunded (total)', 'Net deposit', 'Applied', 'Unutilised', 'Deposit status'],
      (data.rows || []).map((r) => [r.admission_number, r.patient_name, r.admission_status, r.received_in_period, r.refunded_in_period, r.received_total, r.refunded_total, r.net_deposit, r.applied, r.unutilised, r.status]),
    ];
  }
  if (kind === 'doctor-payouts') {
    return [
      ['Doctor', 'Consults', 'Consult fees', 'IP visits', 'Visit fees', 'OT surgeon', 'Surgeon fees', 'OT anaesthetist', 'Anaesthetist fees', 'Gross', 'Payout (computed)', 'Hospital share'],
      (data.rows || []).map((r) => [r.doctor_name, r.consultation_count, r.consultation_amount, r.ip_visit_count, r.ip_visit_amount, r.ot_surgeon_count, r.ot_surgeon_amount, r.ot_anaesthetist_count, r.ot_anaesthetist_amount, r.gross_attributable, r.payout, r.hospital_share]),
    ];
  }
  if (kind === 'day-book') {
    return [
      ['Date', 'Source', 'Particulars', 'Mode', 'Reference', 'Receipt', 'Payment', 'Cash balance'],
      [['', '', 'Opening cash', '', '', '', '', data.opening_cash],
        ...(data.entries || []).map((e) => [e.date, e.source_label, e.description, e.method, e.reference, e.receipt, e.payment, e.cash_balance]),
        ['', '', 'Closing cash', '', '', data.totals?.receipts, data.totals?.payments, data.closing_cash]],
    ];
  }
  if (kind === 'profit-loss') {
    return [
      ['Particulars', 'Current', 'Previous month', 'Change %', 'Same period last year', 'Change %'],
      (data.lines || []).map((l) => [l.line, l.amount, l.previous_month ?? '', l.change_vs_previous_month_pct ?? '', l.last_year ?? '', l.change_vs_last_year_pct ?? '']),
    ];
  }
  if (kind === 'tally-export') {
    return [
      ['Voucher type', 'Vouchers', 'Amount'],
      (data.rows || []).map((r) => [r.voucher_type, r.count, r.amount]),
    ];
  }
  return null;
}

function Kpis({ items }) {
  return (
    <div className="grid grid-cols-2 md:grid-cols-4 gap-3">
      {items.map(([label, val, money]) => (
        <Card key={label}>
          <CardContent className="pt-4 pb-3">
            <div className="text-xs text-gray-500">{label}</div>
            <div className="text-lg font-semibold">{money === false ? (val ?? '—') : formatInr(val)}</div>
          </CardContent>
        </Card>
      ))}
    </div>
  );
}

function Notes({ notes }) {
  if (!notes || !notes.length) return null;
  return (
    <ul className="text-xs text-gray-500 list-disc pl-5 space-y-0.5">
      {notes.map((n) => <li key={n}>{n}</li>)}
    </ul>
  );
}

function Section({ title, subtitle, loading, children }) {
  return (
    <Card>
      <CardHeader>
        <CardTitle className="text-base">{title}</CardTitle>
        {subtitle && <p className="text-xs font-normal text-gray-500 mt-1">{subtitle}</p>}
      </CardHeader>
      <CardContent>
        {loading ? <Loader2 className="h-5 w-5 animate-spin text-gray-400" /> : children}
      </CardContent>
    </Card>
  );
}

const fmtPct = (v) => (v == null ? '—' : `${v > 0 ? '+' : ''}${v}%`);

/** Extra inputs for the finance reports (share %, opening cash, Tally options). */
export function FinanceFilters({ kind, value, onChange }) {
  const set = (k) => (e) => onChange({ ...value, [k]: e?.target ? e.target.value : e });
  if (kind === 'doctor-payouts') {
    return (
      <div className="shrink-0">
        <Label className="text-xs text-gray-500">Doctor share %</Label>
        <Input type="number" min="0" max="100" step="1" value={value.share_pct} onChange={set('share_pct')} className="w-[96px] h-9" />
      </div>
    );
  }
  if (kind === 'day-book') {
    return (
      <div className="shrink-0">
        <Label className="text-xs text-gray-500">Opening cash (start of records)</Label>
        <Input type="number" step="0.01" value={value.opening_balance} onChange={set('opening_balance')} className="w-[140px] h-9" />
      </div>
    );
  }
  if (kind === 'tally-export') {
    return (
      <>
        <div className="shrink-0">
          <Label className="text-xs text-gray-500">Vouchers</Label>
          <Select value={value.granularity} onValueChange={set('granularity')}>
            <SelectTrigger className="h-9 w-[150px]"><SelectValue /></SelectTrigger>
            <SelectContent>
              <SelectItem value="daily">Daily summary</SelectItem>
              <SelectItem value="invoice">Per invoice</SelectItem>
            </SelectContent>
          </Select>
        </div>
        <div className="shrink-0">
          <Label className="text-xs text-gray-500">Include</Label>
          <Select value={value.include} onValueChange={set('include')}>
            <SelectTrigger className="h-9 w-[200px]"><SelectValue /></SelectTrigger>
            <SelectContent>
              <SelectItem value="sales,receipts,purchases">Sales, receipts, purchases</SelectItem>
              <SelectItem value="sales">Sales only</SelectItem>
              <SelectItem value="receipts">Receipts only</SelectItem>
              <SelectItem value="purchases">Purchases only</SelectItem>
            </SelectContent>
          </Select>
        </div>
        <div className="shrink-0">
          <Label className="text-xs text-gray-500">Ledger masters</Label>
          <Select value={value.include_masters} onValueChange={set('include_masters')}>
            <SelectTrigger className="h-9 w-[150px]"><SelectValue /></SelectTrigger>
            <SelectContent>
              <SelectItem value="false">Vouchers only</SelectItem>
              <SelectItem value="true">Also create ledgers</SelectItem>
            </SelectContent>
          </Select>
        </div>
        <div className="shrink-0">
          <Label className="text-xs text-gray-500">Tally company (optional)</Label>
          <Input value={value.company} onChange={set('company')} placeholder="Open company" className="w-[180px] h-9" />
        </div>
      </>
    );
  }
  return null;
}

/** Body of the finance reports. Returns null for other report ids. */
export function FinanceReportView({ kind, data, loading }) {
  const v = data || {};
  const t = v.totals || {};
  if (kind === 'insurance-claims') {
    const group = [
      { key: 'count', label: 'Claims', align: 'right' },
      { key: 'claimed', label: 'Claimed', align: 'right', money: true },
      { key: 'approved', label: 'Approved', align: 'right', money: true },
      { key: 'settled', label: 'Settled', align: 'right', money: true },
      { key: 'outstanding', label: 'Outstanding', align: 'right', money: true },
    ];
    return (
      <>
        <Kpis items={[['Claims', t.count, false], ['Claimed', t.claimed], ['Settled', t.settled], ['Outstanding', t.outstanding]]} />
        <div className="grid md:grid-cols-3 gap-4">
          <Section title="By claim status" loading={loading}>
            <MoneyTable columns={[{ key: 'claim_status', label: 'Status' }, ...group]} rows={v.by_status || []} />
          </Section>
          <Section title="By insurer" loading={loading}>
            <MoneyTable columns={[{ key: 'insurer', label: 'Insurer' }, ...group]} rows={v.by_insurer || []} />
          </Section>
          <Section title="Pending ageing (days)" subtitle={t.average_pending_age_days != null ? `Average ${t.average_pending_age_days} days` : null} loading={loading}>
            <MoneyTable
              columns={[{ key: 'bucket', label: 'Age' }, { key: 'count', label: 'Claims', align: 'right' }, { key: 'outstanding', label: 'Outstanding', align: 'right', money: true }]}
              rows={v.aging || []}
            />
          </Section>
        </div>
        <Section title="Claims" loading={loading}>
          <MoneyTable
            columns={[
              { key: 'admission_number', label: 'Admission' },
              { key: 'patient_name', label: 'Patient' },
              { key: 'insurer', label: 'Insurer' },
              { key: 'tpa', label: 'TPA', emptyDash: true },
              { key: 'claim_reference', label: 'Claim ref', emptyDash: true },
              { key: 'claim_status', label: 'Status' },
              { key: 'claim_submitted_at', label: 'Submitted', emptyDash: true },
              { key: 'claimed', label: 'Claimed', align: 'right', money: true },
              { key: 'approved', label: 'Approved', align: 'right', money: true },
              { key: 'settled', label: 'Settled', align: 'right', money: true },
              { key: 'outstanding', label: 'Outstanding', align: 'right', money: true },
              { key: 'pending_age_days', label: 'Age', align: 'right', emptyDash: true },
              { key: 'settlement_status', label: 'Settlement' },
            ]}
            rows={(v.rows || []).map((r) => ({ ...r, _key: r.admission_id }))}
            totals={t}
          />
          <div className="mt-3"><Notes notes={v.notes} /></div>
        </Section>
      </>
    );
  }
  if (kind === 'deposit-register') {
    return (
      <>
        <Kpis items={[['Received (period)', t.received_in_period], ['Refunded (period)', t.refunded_in_period], ['Applied to bills', t.applied], ['Unutilised', t.unutilised]]} />
        <Section title="Per admission" subtitle={`Refund due ${formatInr(t.refund_due)} · Held on open admissions ${formatInr(t.held)}`} loading={loading}>
          <MoneyTable
            columns={[
              { key: 'admission_number', label: 'Admission' },
              { key: 'patient_name', label: 'Patient' },
              { key: 'admission_status', label: 'Status' },
              { key: 'received_in_period', label: 'Received (period)', align: 'right', money: true },
              { key: 'refunded_in_period', label: 'Refunded (period)', align: 'right', money: true },
              { key: 'net_deposit', label: 'Net deposit', align: 'right', money: true },
              { key: 'applied', label: 'Applied', align: 'right', money: true },
              { key: 'unutilised', label: 'Unutilised', align: 'right', money: true },
              { key: 'status', label: 'Deposit status' },
            ]}
            rows={(v.rows || []).map((r) => ({ ...r, _key: r.admission_id }))}
            totals={t}
          />
        </Section>
        <Section title="Deposit entries" loading={loading}>
          <MoneyTable
            columns={[
              { key: 'date', label: 'Date' },
              { key: 'deposit_number', label: 'Receipt #' },
              { key: 'admission_number', label: 'Admission' },
              { key: 'patient_name', label: 'Patient' },
              { key: 'deposit_type', label: 'Type' },
              { key: 'method', label: 'Mode' },
              { key: 'received', label: 'Received', align: 'right', money: true },
              { key: 'refunded', label: 'Refunded', align: 'right', money: true },
            ]}
            rows={(v.entries || []).map((r) => ({ ...r, _key: r.deposit_number }))}
          />
          <div className="mt-3"><Notes notes={v.notes} /></div>
        </Section>
      </>
    );
  }
  if (kind === 'doctor-payouts') {
    const pct = v.share_pct || {};
    return (
      <>
        <div className="rounded-md border border-amber-200 bg-amber-50 px-3 py-2 text-sm text-amber-800">
          Computed statement — billed fees × share % ({pct.consultation ?? 100}%). This is not a record of payments made to doctors.
        </div>
        <Kpis items={[['Doctors', t.doctors, false], ['Gross attributable', t.gross_attributable], ['Payout (computed)', t.payout], ['Hospital share', t.hospital_share]]} />
        <Section title="Doctor payouts" loading={loading}>
          <MoneyTable
            columns={[
              { key: 'doctor_name', label: 'Doctor' },
              { key: 'consultation_count', label: 'Consults', align: 'right' },
              { key: 'consultation_amount', label: 'Consult fees', align: 'right', money: true },
              { key: 'ip_visit_count', label: 'IP visits', align: 'right' },
              { key: 'ip_visit_amount', label: 'Visit fees', align: 'right', money: true },
              { key: 'ot_surgeon_count', label: 'OT (surgeon)', align: 'right' },
              { key: 'ot_surgeon_amount', label: 'Surgeon fees', align: 'right', money: true },
              { key: 'ot_anaesthetist_count', label: 'OT (anaes.)', align: 'right' },
              { key: 'ot_anaesthetist_amount', label: 'Anaes. fees', align: 'right', money: true },
              { key: 'gross_attributable', label: 'Gross', align: 'right', money: true },
              { key: 'payout', label: 'Payout', align: 'right', money: true },
              { key: 'hospital_share', label: 'Hospital share', align: 'right', money: true },
            ]}
            rows={(v.rows || []).map((r) => ({ ...r, _key: r.doctor_id || r.doctor_name }))}
            totals={t}
          />
          <div className="mt-3"><Notes notes={v.notes} /></div>
        </Section>
      </>
    );
  }
  if (kind === 'day-book') {
    return (
      <>
        <Kpis items={[['Opening cash', v.opening_cash], ['Receipts (all modes)', t.receipts], ['Payments (all modes)', t.payments], ['Closing cash', v.closing_cash]]} />
        <div className="grid md:grid-cols-2 gap-4">
          <Section title="Daily cash summary" loading={loading}>
            <MoneyTable
              columns={[
                { key: 'date', label: 'Date' },
                { key: 'opening_cash', label: 'Opening', align: 'right', money: true },
                { key: 'cash_receipts', label: 'Cash in', align: 'right', money: true },
                { key: 'cash_payments', label: 'Cash out', align: 'right', money: true },
                { key: 'closing_cash', label: 'Closing', align: 'right', money: true },
              ]}
              rows={(v.days || []).map((r) => ({ ...r, _key: r.date }))}
            />
          </Section>
          <Section title="By mode" loading={loading}>
            <MoneyTable
              columns={[
                { key: 'method', label: 'Mode' },
                { key: 'receipts', label: 'Receipts', align: 'right', money: true },
                { key: 'payments', label: 'Payments', align: 'right', money: true },
                { key: 'net', label: 'Net', align: 'right', money: true },
              ]}
              rows={(v.by_method || []).map((r) => ({ ...r, _key: r.method }))}
            />
          </Section>
        </div>
        <Section title="Day book" loading={loading}>
          <MoneyTable
            columns={[
              { key: 'date', label: 'Date' },
              { key: 'source_label', label: 'Source' },
              { key: 'description', label: 'Particulars' },
              { key: 'method', label: 'Mode' },
              { key: 'reference', label: 'Ref', emptyDash: true },
              { key: 'receipt', label: 'Receipt', align: 'right', money: true },
              { key: 'payment', label: 'Payment', align: 'right', money: true },
              { key: 'cash_balance', label: 'Cash balance', align: 'right', money: true },
            ]}
            rows={(v.entries || []).map((r, i) => ({ ...r, _key: `${r.date}-${r.source}-${r.method}-${i}` }))}
            totals={{ receipt: t.receipts, payment: t.payments, cash_balance: v.closing_cash }}
          />
          <div className="mt-3"><Notes notes={v.notes} /></div>
        </Section>
      </>
    );
  }
  if (kind === 'profit-loss') {
    const comp = v.comparisons || {};
    const pm = comp.previous_month;
    const ly = comp.last_year;
    return (
      <>
        <Kpis items={[['Net revenue', v.total_revenue], ['Gross profit', v.gross_profit], ['Expenses', v.total_expenses], ['Net profit', v.net_profit]]} />
        <Section
          title="Profit & loss"
          subtitle={pm && ly ? `Previous month ${pm.date_from} – ${pm.date_to} · Last year ${ly.date_from} – ${ly.date_to}` : null}
          loading={loading}
        >
          <div className="overflow-x-auto">
            <table className="w-full text-sm">
              <thead>
                <tr className="border-b text-left text-gray-500">
                  <th className="pb-2 pr-3">Particulars</th>
                  <th className="pb-2 pr-3 text-right">Current</th>
                  <th className="pb-2 pr-3 text-right">Previous month</th>
                  <th className="pb-2 pr-3 text-right">Change</th>
                  <th className="pb-2 pr-3 text-right">Last year</th>
                  <th className="pb-2 pr-3 text-right">Change</th>
                </tr>
              </thead>
              <tbody>
                {(v.lines || []).map((l) => (
                  <tr key={l.key} className={`border-b ${l.bold ? 'font-semibold bg-gray-50' : ''}`}>
                    <td className="py-2 pr-3">{l.line}</td>
                    <td className="py-2 pr-3 text-right whitespace-nowrap">{formatInr(l.amount)}</td>
                    <td className="py-2 pr-3 text-right whitespace-nowrap">{l.previous_month == null ? '—' : formatInr(l.previous_month)}</td>
                    <td className="py-2 pr-3 text-right whitespace-nowrap">{fmtPct(l.change_vs_previous_month_pct)}</td>
                    <td className="py-2 pr-3 text-right whitespace-nowrap">{l.last_year == null ? '—' : formatInr(l.last_year)}</td>
                    <td className="py-2 pr-3 text-right whitespace-nowrap">{fmtPct(l.change_vs_last_year_pct)}</td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
        </Section>
        <div className="grid md:grid-cols-2 gap-4">
          <Section title="Revenue by module" loading={loading}>
            <MoneyTable
              columns={[
                { key: 'module_label', label: 'Module' },
                { key: 'gross_billed', label: 'Billed', align: 'right', money: true },
                { key: 'gst', label: 'GST', align: 'right', money: true },
                { key: 'returns', label: 'Returns', align: 'right', money: true },
                { key: 'net_revenue', label: 'Net', align: 'right', money: true },
              ]}
              rows={(v.revenue || []).map((r) => ({ ...r, _key: r.module }))}
            />
          </Section>
          <Section title="COGS & purchases" loading={loading}>
            <MoneyTable
              columns={[{ key: 'item', label: 'Item' }, { key: 'amount', label: 'Amount', align: 'right', money: true }]}
              rows={[
                { _key: 'c1', item: 'Pharmacy cost of sales', amount: v.cogs?.cost_of_sales },
                { _key: 'c2', item: 'Less: restocked returns at cost', amount: v.cogs?.returns_at_cost },
                { _key: 'c3', item: 'Net COGS', amount: v.cogs?.net_cogs },
                { _key: 'p1', item: 'Purchases (taxable, net of returns)', amount: v.purchases?.taxable },
                { _key: 'p2', item: 'Purchases total incl. GST', amount: v.purchases?.grand_total },
                { _key: 'p3', item: 'Supplier payments made', amount: v.purchases?.supplier_payments },
              ]}
            />
          </Section>
        </div>
        <Notes notes={v.notes} />
      </>
    );
  }
  if (kind === 'tally-export') {
    return (
      <>
        <Kpis items={[['Vouchers', v.voucher_count, false], ['Ledgers used', (v.ledgers || []).length, false]]} />
        <div className="grid md:grid-cols-2 gap-4">
          <Section title="Vouchers" subtitle="Download with Export → Tally XML" loading={loading}>
            <MoneyTable
              columns={[
                { key: 'voucher_type', label: 'Type' },
                { key: 'count', label: 'Vouchers', align: 'right' },
                { key: 'amount', label: 'Amount', align: 'right', money: true },
              ]}
              rows={(v.rows || []).map((r) => ({ ...r, _key: r.voucher_type }))}
            />
          </Section>
          <Section title="Ledgers (must exist in Tally, or include ledger masters)" loading={loading}>
            <MoneyTable
              columns={[{ key: 'ledger', label: 'Ledger' }, { key: 'group', label: 'Tally group' }]}
              rows={(v.ledgers || []).map((r) => ({ ...r, _key: r.ledger }))}
            />
          </Section>
        </div>
        <Notes notes={v.notes} />
      </>
    );
  }
  return null;
}
