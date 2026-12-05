import React, { useCallback, useEffect, useMemo, useState } from 'react';
import axios from 'axios';
import { Dialog, DialogContent, DialogHeader, DialogTitle } from '../ui/dialog';
import { Tabs, TabsContent, TabsList, TabsTrigger } from '../ui/tabs';
import { Button } from '../ui/button';
import { Input } from '../ui/input';
import { Badge } from '../ui/badge';
import { Select, SelectContent, SelectItem, SelectTrigger, SelectValue } from '../ui/select';
import {
  BarChart3, Loader2, RefreshCw, TrendingUp, Package, ShoppingCart, Truck, Building2, ChevronLeft, ChevronRight,
} from 'lucide-react';
import { usePharmacyStore } from '../../contexts/PharmacyStoreContext';
import { formatMoney } from '../../utils/pharmacyUnits';

/**
 * Item-level insights for one medicine: sales / margin KPIs, 12-month trend,
 * sales lines, purchase lines, stock by batch and supplier comparison.
 *
 * Backend: /api/pharmacy/medicines/{id}/insights | sales-history | purchase-ledger
 * (requires the pharmacy `view_reports` permission).
 */

const PAGE_SIZE = 50;

const RANGES = [
  { value: '30', label: 'Last 30 days' },
  { value: '90', label: 'Last 90 days' },
  { value: '365', label: 'Last 12 months' },
  { value: 'all', label: 'All time' },
  { value: 'custom', label: 'Custom' },
];

function isoDaysAgo(days) {
  const d = new Date();
  d.setDate(d.getDate() - days);
  return d.toISOString().slice(0, 10);
}

function errText(e) {
  const d = e?.response?.data?.detail;
  if (typeof d === 'string') return d;
  if (Array.isArray(d)) return d.map((x) => x?.msg || JSON.stringify(x)).join('; ');
  return e?.message || 'Request failed';
}

const money = (v) => `₹${formatMoney(v || 0)}`;
const qtyFmt = (v) => (Number(v) || 0).toLocaleString(undefined, { maximumFractionDigits: 2 });
const fmtDate = (v) => (v ? new Date(v).toLocaleDateString() : '—');
const fmtDateTime = (v) => (v ? new Date(v).toLocaleString() : '—');

function Kpi({ label, value, sub, tone }) {
  const toneCls = tone === 'good' ? 'text-green-700' : tone === 'bad' ? 'text-red-600' : 'text-gray-900';
  return (
    <div className="rounded-md border bg-white p-3">
      <div className="text-[11px] uppercase tracking-wide text-gray-500">{label}</div>
      <div className={`text-lg font-semibold tabular-nums ${toneCls}`}>{value}</div>
      {sub ? <div className="text-[11px] text-gray-500 mt-0.5">{sub}</div> : null}
    </div>
  );
}

function TrendChart({ rows }) {
  const [metric, setMetric] = useState('revenue');
  const max = Math.max(1, ...rows.map((r) => Math.abs(Number(r[metric]) || 0)));
  const label = (m) => {
    const [y, mo] = m.split('-');
    return new Date(Number(y), Number(mo) - 1, 1).toLocaleDateString(undefined, { month: 'short', year: '2-digit' });
  };
  const fmt = (v) => (metric === 'qty' ? qtyFmt(v) : money(v));
  return (
    <div className="rounded-md border bg-white p-3">
      <div className="flex items-center justify-between mb-2">
        <div className="text-sm font-medium flex items-center gap-1">
          <TrendingUp className="h-4 w-4 text-indigo-500" /> Monthly trend (12 months)
        </div>
        <div className="flex gap-1">
          {[['revenue', 'Revenue'], ['margin', 'Margin'], ['qty', 'Qty']].map(([k, l]) => (
            <Button key={k} size="sm" variant={metric === k ? 'default' : 'outline'} className="h-7 text-xs"
              onClick={() => setMetric(k)}>{l}</Button>
          ))}
        </div>
      </div>
      <div className="flex items-end gap-1 h-40">
        {rows.map((r) => {
          const v = Number(r[metric]) || 0;
          const h = Math.round((Math.abs(v) / max) * 100);
          return (
            <div key={r.month} className="flex-1 flex flex-col items-center justify-end h-full min-w-0"
              title={`${label(r.month)} — Qty ${qtyFmt(r.qty)}, Revenue ${money(r.revenue)}, Margin ${money(r.margin)}`}>
              <div className="text-[9px] text-gray-500 tabular-nums truncate w-full text-center">
                {v ? fmt(v) : ''}
              </div>
              <div
                className={`w-full rounded-t ${v < 0 ? 'bg-red-400' : metric === 'margin' ? 'bg-emerald-500' : metric === 'qty' ? 'bg-sky-500' : 'bg-indigo-500'}`}
                style={{ height: `${Math.max(v ? 2 : 0, h)}%` }}
              />
            </div>
          );
        })}
      </div>
      <div className="flex gap-1 mt-1">
        {rows.map((r) => (
          <div key={r.month} className="flex-1 text-[9px] text-gray-500 text-center truncate">{label(r.month)}</div>
        ))}
      </div>
    </div>
  );
}

function Pager({ page, total, onPage }) {
  const pages = Math.max(1, Math.ceil(total / PAGE_SIZE));
  if (pages <= 1) return null;
  return (
    <div className="flex items-center justify-end gap-2 pt-2 text-xs text-gray-600">
      <span>Page {page} of {pages} ({total} rows)</span>
      <Button size="sm" variant="outline" className="h-7" disabled={page <= 1} onClick={() => onPage(page - 1)}>
        <ChevronLeft className="h-3 w-3" />
      </Button>
      <Button size="sm" variant="outline" className="h-7" disabled={page >= pages} onClick={() => onPage(page + 1)}>
        <ChevronRight className="h-3 w-3" />
      </Button>
    </div>
  );
}

function SimpleTable({ head, children, empty }) {
  return (
    <div className="overflow-x-auto">
      <table className="w-full text-xs">
        <thead>
          <tr className="border-b text-left text-gray-600">
            {head.map((h) => (
              <th key={h} className={`py-2 pr-3 whitespace-nowrap ${h.startsWith('#') ? 'text-right' : ''}`}>
                {h.replace(/^#/, '')}
              </th>
            ))}
          </tr>
        </thead>
        <tbody>{children}</tbody>
      </table>
      {empty ? <p className="text-center py-6 text-gray-500 text-sm">{empty}</p> : null}
    </div>
  );
}

const num = 'py-1.5 pr-3 text-right tabular-nums whitespace-nowrap';
const cell = 'py-1.5 pr-3 whitespace-nowrap';

export default function MedicineInsightsDialog({ open, onOpenChange, medicine }) {
  const { stores, activeStoreId } = usePharmacyStore();
  const [range, setRange] = useState('90');
  const [customFrom, setCustomFrom] = useState(isoDaysAgo(30));
  const [customTo, setCustomTo] = useState(new Date().toISOString().slice(0, 10));
  const [storeId, setStoreId] = useState('');
  const [tab, setTab] = useState('sales');
  const [data, setData] = useState(null);
  const [loading, setLoading] = useState(false);
  const [error, setError] = useState('');
  const [sales, setSales] = useState({ rows: [], total: 0, totals: null });
  const [salesPage, setSalesPage] = useState(1);
  const [purchases, setPurchases] = useState({ rows: [], total: 0 });
  const [purPage, setPurPage] = useState(1);
  const [subLoading, setSubLoading] = useState(false);

  const mid = medicine?.id || medicine?.medicine_id;

  useEffect(() => {
    if (open) {
      setStoreId(activeStoreId ? String(activeStoreId) : '');
      setSalesPage(1);
      setPurPage(1);
      setTab('sales');
    }
  }, [open, mid, activeStoreId]);

  const params = useMemo(() => {
    const p = {};
    if (range === 'custom') {
      if (customFrom) p.date_from = customFrom;
      if (customTo) p.date_to = customTo;
    } else if (range !== 'all') {
      p.date_from = isoDaysAgo(Number(range) - 1);
      p.date_to = new Date().toISOString().slice(0, 10);
    }
    if (storeId) p.store_id = Number(storeId);
    return p;
  }, [range, customFrom, customTo, storeId]);

  const loadInsights = useCallback(async () => {
    if (!open || !mid) return;
    setLoading(true);
    setError('');
    try {
      const r = await axios.get(`/api/pharmacy/medicines/${mid}/insights`, { params });
      setData(r.data);
    } catch (e) {
      setError(errText(e));
      setData(null);
    } finally {
      setLoading(false);
    }
  }, [open, mid, params]);

  useEffect(() => { loadInsights(); }, [loadInsights]);
  useEffect(() => { setSalesPage(1); setPurPage(1); }, [params]);

  useEffect(() => {
    if (!open || !mid || tab !== 'sales') return;
    let cancelled = false;
    setSubLoading(true);
    axios.get(`/api/pharmacy/medicines/${mid}/sales-history`, {
      params: { ...params, page: salesPage, page_size: PAGE_SIZE },
    }).then((r) => { if (!cancelled) setSales(r.data); })
      .catch((e) => { if (!cancelled) setError(errText(e)); })
      .finally(() => { if (!cancelled) setSubLoading(false); });
    return () => { cancelled = true; };
  }, [open, mid, tab, params, salesPage]);

  useEffect(() => {
    if (!open || !mid || tab !== 'purchases') return;
    let cancelled = false;
    setSubLoading(true);
    axios.get(`/api/pharmacy/medicines/${mid}/purchase-ledger`, {
      params: { ...params, page: purPage, page_size: PAGE_SIZE },
    }).then((r) => { if (!cancelled) setPurchases(r.data); })
      .catch((e) => { if (!cancelled) setError(errText(e)); })
      .finally(() => { if (!cancelled) setSubLoading(false); });
    return () => { cancelled = true; };
  }, [open, mid, tab, params, purPage]);

  const k = data?.kpis;
  const st = data?.stock;

  return (
    <Dialog open={open} onOpenChange={onOpenChange}>
      <DialogContent className="max-w-6xl w-[96vw] max-h-[92vh] overflow-y-auto">
        <DialogHeader>
          <DialogTitle className="flex items-center gap-2">
            <BarChart3 className="h-5 w-5 text-indigo-500" />
            <span>{data?.name || medicine?.name || medicine?.medicine_name || 'Medicine'} — insights</span>
            {data?.medicine_code ? <Badge variant="outline" className="font-mono text-[10px]">{data.medicine_code}</Badge> : null}
          </DialogTitle>
          {(data?.generic_name || data?.manufacturer) ? (
            <div className="text-xs text-gray-500">
              {[data.generic_name, data.manufacturer].filter(Boolean).join(' • ')}
            </div>
          ) : null}
        </DialogHeader>

        <div className="flex flex-wrap items-center gap-2">
          <Select value={range} onValueChange={setRange}>
            <SelectTrigger className="w-40 h-8"><SelectValue /></SelectTrigger>
            <SelectContent>
              {RANGES.map((r) => <SelectItem key={r.value} value={r.value}>{r.label}</SelectItem>)}
            </SelectContent>
          </Select>
          {range === 'custom' ? (
            <>
              <Input type="date" className="h-8 w-40" value={customFrom} onChange={(e) => setCustomFrom(e.target.value)} />
              <span className="text-xs text-gray-500">to</span>
              <Input type="date" className="h-8 w-40" value={customTo} onChange={(e) => setCustomTo(e.target.value)} />
            </>
          ) : null}
          {stores.length > 1 ? (
            <Select value={storeId || 'all'} onValueChange={(v) => setStoreId(v === 'all' ? '' : v)}>
              <SelectTrigger className="w-48 h-8"><SelectValue placeholder="All stores" /></SelectTrigger>
              <SelectContent>
                <SelectItem value="all">All stores</SelectItem>
                {stores.map((s) => <SelectItem key={s.id} value={String(s.id)}>{s.name}</SelectItem>)}
              </SelectContent>
            </Select>
          ) : null}
          <Button size="sm" variant="outline" className="h-8" onClick={loadInsights} disabled={loading}>
            {loading ? <Loader2 className="h-3 w-3 animate-spin" /> : <RefreshCw className="h-3 w-3" />}
          </Button>
        </div>

        {error ? <div className="text-sm text-red-600 border border-red-200 bg-red-50 rounded p-2">{error}</div> : null}

        {loading && !data ? (
          <p className="text-center py-10 text-gray-500 text-sm">Loading…</p>
        ) : k ? (
          <div className="space-y-3">
            <div className="grid grid-cols-2 sm:grid-cols-3 lg:grid-cols-6 gap-2">
              <Kpi label="Net qty sold" value={qtyFmt(k.net_qty)}
                sub={`${qtyFmt(k.qty_sold)} sold • ${qtyFmt(k.qty_returned)} returned${k.free_qty_given ? ` • ${qtyFmt(k.free_qty_given)} free` : ''}`} />
              <Kpi label="Revenue (ex-tax)" value={money(k.revenue)}
                sub={`${k.invoices} invoice${k.invoices === 1 ? '' : 's'} • returns ${money(k.returns_value)}`} />
              <Kpi label="COGS" value={money(k.cogs)} sub={`Discount given ${money(k.discount)}`} />
              <Kpi label="Margin" value={money(k.margin)} tone={k.margin < 0 ? 'bad' : 'good'}
                sub={`${Number(k.margin_pct || 0).toFixed(2)}% of revenue`} />
              <Kpi label="Avg sell / tab" value={money(k.avg_selling_price)}
                sub={k.avg_purchase_cost != null ? `Avg cost / tab ${money(k.avg_purchase_cost)}` : 'No purchases in range'} />
              <Kpi label="Stock on hand" value={qtyFmt(st?.quantity)}
                sub={st?.days_of_cover != null ? `≈ ${qtyFmt(st.days_of_cover)} days of cover` : 'No sales in last 30 days'} />
            </div>
            <div className="grid grid-cols-2 sm:grid-cols-3 lg:grid-cols-6 gap-2">
              <Kpi label="Stock value @ cost" value={money(st?.value_cost)} />
              <Kpi label="Stock value @ MRP" value={money(st?.value_mrp)} />
              <Kpi label="Nearest expiry" value={fmtDate(st?.nearest_expiry)} />
              <Kpi label="Last sale" value={fmtDate(k.last_sale_date)} />
              <Kpi label="Last purchase" value={fmtDate(k.last_purchase_date)}
                sub={k.last_purchase_supplier ? `${k.last_purchase_supplier} @ ${money(k.last_purchase_rate)}/strip` : null} />
              <Kpi label="Purchased in range" value={qtyFmt(k.qty_purchased)}
                sub={k.avg_purchase_rate != null ? `Avg ${money(k.avg_purchase_rate)}/strip` : null} />
            </div>

            <div className="grid lg:grid-cols-3 gap-3">
              <div className="lg:col-span-2">
                <TrendChart rows={data.monthly_trend || []} />
              </div>
              <div className="rounded-md border bg-white p-3 space-y-3 text-xs">
                <div>
                  <div className="text-sm font-medium mb-1">Top prescribing doctors</div>
                  {(data.top_doctors || []).length === 0 ? <div className="text-gray-500">—</div> : data.top_doctors.map((d) => (
                    <div key={d.name} className="flex justify-between gap-2 py-0.5">
                      <span className="truncate">{d.name}</span>
                      <span className="tabular-nums text-gray-600">{qtyFmt(d.qty)} • {money(d.revenue)}</span>
                    </div>
                  ))}
                </div>
                <div>
                  <div className="text-sm font-medium mb-1">Top patients</div>
                  {(data.top_patients || []).length === 0 ? <div className="text-gray-500">—</div> : data.top_patients.map((p) => (
                    <div key={`${p.name}-${p.phone || ''}`} className="flex justify-between gap-2 py-0.5">
                      <span className="truncate">{p.name}{p.phone ? <span className="text-gray-400"> · {p.phone}</span> : null}</span>
                      <span className="tabular-nums text-gray-600">{qtyFmt(p.qty)} • {money(p.revenue)}</span>
                    </div>
                  ))}
                </div>
              </div>
            </div>

            <Tabs value={tab} onValueChange={setTab}>
              <TabsList>
                <TabsTrigger value="sales"><ShoppingCart className="h-3 w-3 mr-1" /> Sales history</TabsTrigger>
                <TabsTrigger value="purchases"><Truck className="h-3 w-3 mr-1" /> Purchase history</TabsTrigger>
                <TabsTrigger value="stock"><Package className="h-3 w-3 mr-1" /> Stock by batch</TabsTrigger>
                <TabsTrigger value="suppliers"><Building2 className="h-3 w-3 mr-1" /> Suppliers</TabsTrigger>
              </TabsList>

              <TabsContent value="sales">
                {subLoading && tab === 'sales' ? <p className="text-xs text-gray-500 py-2">Loading…</p> : null}
                {sales.totals ? (
                  <div className="text-xs text-gray-600 py-1">
                    Lines in range (before returns): qty {qtyFmt(sales.totals.quantity)} • net {money(sales.totals.net_amount)} •
                    cost {money(sales.totals.cost)} • margin {money(sales.totals.margin)} ({Number(sales.totals.margin_pct || 0).toFixed(2)}%)
                  </div>
                ) : null}
                <SimpleTable
                  head={['Date', 'Invoice', 'Patient', 'Doctor', 'Batch', '#Qty', '#Rate', '#Disc', '#Tax', '#Total', '#Net ex-tax', '#Cost', '#Margin', '#Ret', 'Store', 'Cashier']}
                  empty={!subLoading && sales.rows.length === 0 ? 'No sales in this range' : null}
                >
                  {sales.rows.map((r) => (
                    <tr key={r.sale_item_id} className="border-b hover:bg-gray-50">
                      <td className={cell}>{fmtDateTime(r.sale_date)}</td>
                      <td className={`${cell} font-mono`}>{r.sale_number}</td>
                      <td className={cell}>{r.patient_name || '—'}</td>
                      <td className={cell}>{r.doctor_name || '—'}</td>
                      <td className={`${cell} font-mono`}>{r.batch_number || '—'}</td>
                      <td className={num}>{qtyFmt(r.quantity)}{r.free_quantity ? <span className="text-gray-400"> +{qtyFmt(r.free_quantity)}</span> : null}</td>
                      <td className={num}>{money(r.rate)}</td>
                      <td className={num}>{r.discount ? money(r.discount) : '—'}</td>
                      <td className={num}>{money(r.tax)}</td>
                      <td className={num}>{money(r.line_total)}</td>
                      <td className={num}>{money(r.net_amount)}</td>
                      <td className={num}>{money(r.cost)}</td>
                      <td className={`${num} ${r.margin < 0 ? 'text-red-600' : 'text-green-700'}`}>
                        {money(r.margin)} <span className="text-gray-400">({Number(r.margin_pct || 0).toFixed(1)}%)</span>
                      </td>
                      <td className={num}>{r.returned_qty ? qtyFmt(r.returned_qty) : '—'}</td>
                      <td className={cell}>{r.store_name || '—'}</td>
                      <td className={cell}>{r.cashier || '—'}</td>
                    </tr>
                  ))}
                </SimpleTable>
                <Pager page={salesPage} total={sales.total} onPage={setSalesPage} />
              </TabsContent>

              <TabsContent value="purchases">
                {subLoading && tab === 'purchases' ? <p className="text-xs text-gray-500 py-2">Loading…</p> : null}
                <SimpleTable
                  head={['Date', 'Purchase', 'Invoice', 'Supplier', 'Batch', 'Expiry', '#Qty', '#Free', '#Rate/strip', '#Δ vs prev', '#MRP', '#Tax %', '#Line total', '#Cost/tab', 'Store', 'Status']}
                  empty={!subLoading && purchases.rows.length === 0 ? 'No purchases in this range' : null}
                >
                  {purchases.rows.map((r) => (
                    <tr key={r.purchase_item_id} className="border-b hover:bg-gray-50">
                      <td className={cell}>{fmtDate(r.entry_date)}</td>
                      <td className={`${cell} font-mono`}>{r.purchase_number}</td>
                      <td className={cell}>{r.invoice_number || '—'}</td>
                      <td className={cell}>{r.supplier_name || '—'}</td>
                      <td className={`${cell} font-mono`}>{r.batch_number}</td>
                      <td className={cell}>{fmtDate(r.expiry_date)}</td>
                      <td className={num}>{qtyFmt(r.quantity)}</td>
                      <td className={num}>{r.free_quantity ? qtyFmt(r.free_quantity) : '—'}</td>
                      <td className={num}>{money(r.purchase_rate)}</td>
                      <td className={`${num} ${r.rate_change_pct > 0 ? 'text-red-600' : r.rate_change_pct < 0 ? 'text-green-700' : ''}`}>
                        {r.rate_change_pct == null ? '—' : `${r.rate_change_pct > 0 ? '+' : ''}${Number(r.rate_change_pct).toFixed(1)}%`}
                      </td>
                      <td className={num}>{money(r.mrp)}</td>
                      <td className={num}>{Number(r.tax_pct || 0).toFixed(1)}</td>
                      <td className={num}>{money(r.line_total)}</td>
                      <td className={num}>{money(r.effective_cost_per_tab)}</td>
                      <td className={cell}>{r.store_name || '—'}</td>
                      <td className={cell}>
                        {r.status === 'confirmed' ? 'Confirmed' : <Badge variant="outline" className="text-[10px]">{r.status}</Badge>}
                      </td>
                    </tr>
                  ))}
                </SimpleTable>
                <Pager page={purPage} total={purchases.total} onPage={setPurPage} />
              </TabsContent>

              <TabsContent value="stock">
                {(st?.by_store || []).length > 1 ? (
                  <div className="flex flex-wrap gap-2 py-2">
                    {st.by_store.map((s) => (
                      <div key={s.store_id ?? 'none'} className="rounded border px-2 py-1 text-xs">
                        <span className="font-medium">{s.store_name || 'Unassigned'}</span>: {qtyFmt(s.quantity)} tabs •
                        {' '}{money(s.value_cost)} cost • {s.batches} batch{s.batches === 1 ? '' : 'es'}
                      </div>
                    ))}
                  </div>
                ) : null}
                <SimpleTable
                  head={['Batch', 'Expiry', '#Days left', 'Store', '#Qty (tabs)', '#Tabs/strip', '#Cost/tab', '#MRP/strip', '#Value @ cost', '#Value @ MRP', 'Supplier', 'Received']}
                  empty={(st?.by_batch || []).length === 0 ? 'No stock on hand' : null}
                >
                  {(st?.by_batch || []).map((b) => (
                    <tr key={b.batch_id} className="border-b hover:bg-gray-50">
                      <td className={`${cell} font-mono`}>{b.batch_number}</td>
                      <td className={cell}>{fmtDate(b.expiry_date)}</td>
                      <td className={`${num} ${b.days_to_expiry != null && b.days_to_expiry < 0 ? 'text-red-600 font-medium' : b.days_to_expiry != null && b.days_to_expiry <= 90 ? 'text-orange-600' : ''}`}>
                        {b.days_to_expiry == null ? '—' : b.days_to_expiry}
                      </td>
                      <td className={cell}>{b.store_name || '—'}</td>
                      <td className={num}>{qtyFmt(b.quantity)}</td>
                      <td className={num}>{b.strip_conversion_factor}</td>
                      <td className={num}>{money(b.cost_price)}</td>
                      <td className={num}>{money(b.mrp)}</td>
                      <td className={num}>{money(b.value_cost)}</td>
                      <td className={num}>{money(b.value_mrp)}</td>
                      <td className={cell}>{b.supplier_name || '—'}</td>
                      <td className={cell}>{fmtDate(b.purchase_date)}</td>
                    </tr>
                  ))}
                </SimpleTable>
              </TabsContent>

              <TabsContent value="suppliers">
                <div className="text-xs text-gray-500 py-1">All-time purchases (cheapest average first).</div>
                <SimpleTable
                  head={['Supplier', '#Purchases', '#Qty (strips)', '#Free', '#Avg rate', '#Min', '#Max', '#Eff. cost/tab', '#Last rate', 'Last date']}
                  empty={(data.suppliers || []).length === 0 ? 'No purchases yet' : null}
                >
                  {(data.suppliers || []).map((s) => (
                    <tr key={s.supplier_id} className="border-b hover:bg-gray-50">
                      <td className={cell}>{s.supplier_name}</td>
                      <td className={num}>{s.purchases}</td>
                      <td className={num}>{qtyFmt(s.qty_strips)}</td>
                      <td className={num}>{s.free_strips ? qtyFmt(s.free_strips) : '—'}</td>
                      <td className={num}>{money(s.avg_rate)}</td>
                      <td className={num}>{money(s.min_rate)}</td>
                      <td className={num}>{money(s.max_rate)}</td>
                      <td className={num}>{money(s.avg_effective_cost)}</td>
                      <td className={num}>{money(s.last_rate)}</td>
                      <td className={cell}>{fmtDate(s.last_date)}</td>
                    </tr>
                  ))}
                </SimpleTable>
              </TabsContent>
            </Tabs>
          </div>
        ) : null}
      </DialogContent>
    </Dialog>
  );
}
