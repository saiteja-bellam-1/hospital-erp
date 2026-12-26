import React, { useCallback, useEffect, useMemo, useState } from 'react';
import axios from 'axios';
import { Download, Loader2, Printer, RefreshCw } from 'lucide-react';
import { Button } from '../../../components/ui/button';
import { Card, CardContent, CardHeader, CardTitle } from '../../../components/ui/card';
import { Input } from '../../../components/ui/input';
import { Label } from '../../../components/ui/label';
import { useToast } from '../../../hooks/use-toast';
import { errorDetail } from '../../../utils/apiErrors';
import { localDateString } from '../../../utils/localDate';
import { printPdfFromUrl } from '../../../utils/printPdf';
import { MoneyTable, formatInr } from '../billing/BillingReportControls';
import { downloadFinanceFile } from '../billing/FinanceReports';

const URL_BASE = '/api/hospital/billing/reports/transaction-day-book';
const COLUMN_COUNT = 9;

const displayDate = (iso) => iso.split('-').reverse().join('/');

const summaryColumns = (key, label) => [
  { key, label },
  { key: 'count', label: 'Transactions', align: 'right' },
  { key: 'received', label: 'Received', align: 'right', money: true },
  { key: 'paid', label: 'Paid', align: 'right', money: true },
  { key: 'net', label: 'Net', align: 'right', money: true },
];

const FilterSelect = ({ label, value, onChange, allLabel, options }) => (
  <div>
    <Label className="text-xs">{label}</Label>
    <select
      className="block h-9 min-w-[9rem] rounded-md border bg-background px-2 text-sm"
      aria-label={label}
      value={value}
      onChange={(e) => onChange(e.target.value)}
    >
      <option value="">{allLabel}</option>
      {options.map(([v, text]) => <option key={v} value={v}>{text}</option>)}
    </select>
  </div>
);

/** Every receipt, refund and payment, date by date, with the user who recorded it. */
export default function DayBookPage() {
  const { toast } = useToast();
  const today = localDateString();
  const [dateFrom, setDateFrom] = useState(today);
  const [dateTo, setDateTo] = useState(today);
  const [userId, setUserId] = useState('');
  const [module, setModule] = useState('');
  const [method, setMethod] = useState('');
  const [data, setData] = useState(null);
  const [loading, setLoading] = useState(false);
  const [error, setError] = useState('');
  const [reloadKey, setReloadKey] = useState(0);

  const params = useMemo(() => ({
    date_from: dateFrom,
    date_to: dateTo,
    ...(userId !== '' ? { user_id: userId } : {}),
    ...(module ? { module } : {}),
    ...(method ? { method } : {}),
  }), [dateFrom, dateTo, userId, module, method]);
  const datesReady = Boolean(dateFrom && dateTo);

  useEffect(() => {
    if (!datesReady) return undefined;
    const controller = new AbortController();
    setLoading(true);
    setError('');
    axios.get(URL_BASE, { params, signal: controller.signal })
      .then((res) => { setData(res.data); setLoading(false); })
      .catch((err) => {
        if (axios.isCancel(err)) return;
        setData(null);
        setError(errorDetail(err, 'Could not load the day book.'));
        setLoading(false);
      });
    return () => controller.abort();
  }, [params, datesReady, reloadKey]);

  const changeDates = useCallback((from, to) => {
    setDateFrom(from);
    setDateTo(to);
    // A user, type or mode from the old period may not exist in the new one.
    setUserId('');
    setModule('');
    setMethod('');
  }, []);

  const rowsByDate = useMemo(() => {
    const groups = {};
    (data?.rows || []).forEach((row) => { (groups[row.date] = groups[row.date] || []).push(row); });
    return groups;
  }, [data]);

  const choices = data?.choices || { users: [], modules: [], methods: [] };
  const totals = data?.totals || {};
  const hasRows = (data?.rows || []).length > 0;

  return (
    <div className="space-y-4 min-w-0">
      <div className="flex flex-wrap items-start justify-between gap-3">
        <div>
          <h1 className="text-2xl font-semibold">Day Book</h1>
          <p className="text-sm text-muted-foreground">
            All money received, refunded and paid out, date by date, with the user who recorded it.
          </p>
        </div>
        <div className="flex flex-wrap gap-2">
          <Button variant="outline" size="sm" disabled={!datesReady} onClick={() => setReloadKey((k) => k + 1)}>
            <RefreshCw className="h-4 w-4 mr-2" /> Refresh
          </Button>
          <Button
            variant="outline" size="sm" disabled={!hasRows || loading}
            onClick={() => downloadFinanceFile(`${URL_BASE}.xlsx`, params, `day_book_${dateFrom}_to_${dateTo}.xlsx`)}
          >
            <Download className="h-4 w-4 mr-2" /> Excel
          </Button>
          <Button
            size="sm" disabled={!hasRows || loading}
            onClick={() => printPdfFromUrl(`${URL_BASE}.pdf`, {
              params,
              onError: (message) => toast({ variant: 'destructive', title: 'Print failed', description: message }),
            })}
          >
            <Printer className="h-4 w-4 mr-2" /> Print
          </Button>
        </div>
      </div>

      <Card>
        <CardContent className="flex flex-wrap items-end gap-3 p-4">
          <div>
            <Label className="text-xs" htmlFor="day-book-from">From</Label>
            <Input id="day-book-from" type="date" className="h-9 w-40" value={dateFrom} max={dateTo || undefined}
              onChange={(e) => changeDates(e.target.value, dateTo)} />
          </div>
          <div>
            <Label className="text-xs" htmlFor="day-book-to">To</Label>
            <Input id="day-book-to" type="date" className="h-9 w-40" value={dateTo} min={dateFrom || undefined}
              onChange={(e) => changeDates(dateFrom, e.target.value)} />
          </div>
          <Button variant="outline" size="sm" className="h-9" onClick={() => changeDates(today, today)}>Today</Button>
          <FilterSelect label="User" value={userId} onChange={setUserId} allLabel="All users"
            options={choices.users.map((u) => [String(u.id), u.name])} />
          <FilterSelect label="Type" value={module} onChange={setModule} allLabel="All types"
            options={choices.modules.map((m) => [m.key, m.label])} />
          <FilterSelect label="Mode" value={method} onChange={setMethod} allLabel="All modes"
            options={choices.methods.map((m) => [m.key, m.label])} />
        </CardContent>
      </Card>

      {error ? <p className="text-sm text-red-600">{error}</p> : null}

      {data ? (
        <div className="grid grid-cols-2 gap-3 md:grid-cols-4">
          {[
            ['Transactions', totals.count],
            ['Received', formatInr(totals.received)],
            ['Paid out', formatInr(totals.paid)],
            ['Net', formatInr(totals.net)],
          ].map(([label, value]) => (
            <Card key={label}>
              <CardContent className="p-4">
                <p className="text-xs text-muted-foreground">{label}</p>
                <p className="text-lg font-semibold">{value}</p>
              </CardContent>
            </Card>
          ))}
        </div>
      ) : null}

      <Card>
        <CardHeader>
          <CardTitle className="flex items-center gap-2 text-lg">
            Transactions {loading ? <Loader2 className="h-4 w-4 animate-spin" /> : null}
          </CardTitle>
        </CardHeader>
        <CardContent>
          {!hasRows ? (
            <p className="py-6 text-center text-sm text-muted-foreground">
              {loading ? 'Loading…' : 'No transactions for this selection.'}
            </p>
          ) : (
            <div className="overflow-x-auto">
              <table className="w-full text-sm">
                <thead>
                  <tr className="border-b text-left text-gray-500">
                    {['Time', 'Type', 'Bill / Ref no.', 'Name', 'Particulars', 'Mode', 'User'].map((h) => (
                      <th key={h} className="pb-2 pr-3 whitespace-nowrap">{h}</th>
                    ))}
                    <th className="pb-2 pr-3 text-right">Received</th>
                    <th className="pb-2 pr-3 text-right">Paid</th>
                  </tr>
                </thead>
                {data.days.map((day) => (
                  <tbody key={day.date}>
                    <tr className="bg-muted/50">
                      <td colSpan={COLUMN_COUNT} className="px-2 py-2 font-semibold">{displayDate(day.date)}</td>
                    </tr>
                    {rowsByDate[day.date].map((r, i) => (
                      <tr key={`${r.number}-${i}`} className="border-b align-top">
                        <td className="py-2 pr-3 whitespace-nowrap">{r.time || '—'}</td>
                        <td className="py-2 pr-3 whitespace-nowrap">{r.type}</td>
                        <td className="py-2 pr-3 font-mono text-xs">{r.number || '—'}</td>
                        <td className="py-2 pr-3">{r.party || '—'}</td>
                        <td className="py-2 pr-3">
                          {r.particulars}
                          {r.reference ? <div className="text-xs text-muted-foreground">Ref: {r.reference}</div> : null}
                        </td>
                        <td className="py-2 pr-3 whitespace-nowrap">{r.method_label}</td>
                        <td className="py-2 pr-3">{r.user_name}</td>
                        <td className="py-2 pr-3 text-right whitespace-nowrap">{r.received == null ? '' : formatInr(r.received)}</td>
                        <td className="py-2 pr-3 text-right whitespace-nowrap">{r.paid == null ? '' : formatInr(r.paid)}</td>
                      </tr>
                    ))}
                    <tr className="border-b font-medium">
                      <td colSpan={COLUMN_COUNT - 2} className="py-2 pr-3 text-right">Total for {displayDate(day.date)}</td>
                      <td className="py-2 pr-3 text-right whitespace-nowrap">{formatInr(day.received)}</td>
                      <td className="py-2 pr-3 text-right whitespace-nowrap">{formatInr(day.paid)}</td>
                    </tr>
                  </tbody>
                ))}
              </table>
            </div>
          )}
        </CardContent>
      </Card>

      {hasRows ? (
        <div className="grid gap-4 lg:grid-cols-3">
          {[
            ['By user', 'user_name', 'User', data.by_user],
            ['By type', 'module_label', 'Type', data.by_module],
            ['By mode', 'method_label', 'Mode', data.by_method],
          ].map(([title, key, label, rows]) => (
            <Card key={title}>
              <CardHeader><CardTitle className="text-base">{title}</CardTitle></CardHeader>
              <CardContent><MoneyTable columns={summaryColumns(key, label)} rows={rows} totals={totals} /></CardContent>
            </Card>
          ))}
        </div>
      ) : null}
    </div>
  );
}
