import React, { useEffect, useMemo, useState } from 'react';
import axios from 'axios';
import { Download, Loader2, Printer } from 'lucide-react';
import { Button } from '../../../components/ui/button';
import { Card, CardContent } from '../../../components/ui/card';
import { Input } from '../../../components/ui/input';
import { Label } from '../../../components/ui/label';
import { useToast } from '../../../hooks/use-toast';
import { errorDetail } from '../../../utils/apiErrors';
import { localDateString, localMonthStart } from '../../../utils/localDate';
import { printPdfFromUrl } from '../../../utils/printPdf';
import { downloadFinanceFile } from '../billing/FinanceReports';

const REPORT_URL = '/api/pharmacy/reports/h1-register';

const SCHEDULES = [
  ['h_h1', 'Schedule H & H1'],
  ['h1', 'Schedule H1 only'],
  ['h', 'Schedule H only'],
  ['all', 'All medicines'],
];

/** Schedule H / H1 sales register. The preview shows the same lines that print. */
export default function H1ReportPage() {
  const { toast } = useToast();
  const [dateFrom, setDateFrom] = useState(localMonthStart());
  const [dateTo, setDateTo] = useState(localDateString());
  const [schedule, setSchedule] = useState('h_h1');
  const [data, setData] = useState(null);
  const [loading, setLoading] = useState(false);
  const [error, setError] = useState('');

  const params = useMemo(
    () => ({ date_from: dateFrom, date_to: dateTo, schedule }),
    [dateFrom, dateTo, schedule],
  );

  useEffect(() => {
    if (!params.date_from || !params.date_to) return undefined;
    const controller = new AbortController();
    setLoading(true);
    setError('');
    axios.get(REPORT_URL, { params, signal: controller.signal })
      .then((res) => { setData(res.data); setLoading(false); })
      .catch((err) => {
        if (axios.isCancel(err)) return;
        setData(null);
        setError(errorDetail(err, 'Could not load the H1 report.'));
        setLoading(false);
      });
    return () => controller.abort();
  }, [params]);

  const ready = !!data?.bills && !loading;

  return (
    <div className="space-y-4 min-w-0">
      <div className="flex flex-wrap items-start justify-between gap-3">
        <div>
          <h1 className="text-2xl font-semibold">H1 Report</h1>
          <p className="text-sm text-muted-foreground">Schedule H / H1 drug sales with doctor, patient, batch and expiry.</p>
        </div>
        <div className="flex gap-2">
          <Button
            variant="outline" size="sm" disabled={!ready}
            onClick={() => downloadFinanceFile(`${REPORT_URL}/pdf`, params, `h1_report_${dateFrom}_to_${dateTo}.pdf`)}
          >
            <Download className="h-4 w-4 mr-2" /> PDF
          </Button>
          <Button
            size="sm" disabled={!ready}
            onClick={() => printPdfFromUrl(`${REPORT_URL}/pdf`, {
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
            <Label className="text-xs" htmlFor="h1-from">From</Label>
            <Input id="h1-from" type="date" className="h-9 w-40" value={dateFrom} max={dateTo || undefined}
              onChange={(e) => setDateFrom(e.target.value)} />
          </div>
          <div>
            <Label className="text-xs" htmlFor="h1-to">To</Label>
            <Input id="h1-to" type="date" className="h-9 w-40" value={dateTo} min={dateFrom || undefined}
              onChange={(e) => setDateTo(e.target.value)} />
          </div>
          <div>
            <Label className="text-xs" htmlFor="h1-schedule">Medicines</Label>
            <select id="h1-schedule" className="block h-9 rounded-md border bg-background px-2 text-sm"
              value={schedule} onChange={(e) => setSchedule(e.target.value)}>
              {SCHEDULES.map(([value, label]) => <option key={value} value={value}>{label}</option>)}
            </select>
          </div>
          {loading ? <Loader2 className="h-5 w-5 animate-spin text-muted-foreground" /> : null}
        </CardContent>
      </Card>

      {error ? <p className="text-sm text-red-600">{error}</p> : null}
      {data?.marked_medicines === 0 ? (
        <p className="rounded-md border border-amber-300 bg-amber-50 p-3 text-sm text-amber-900">
          No medicine is marked with this schedule yet, so the report is empty. Tick &quot;Schedule H&quot; or
          &quot;Schedule H1&quot; on the medicine in Pharmacy → Medicines, or choose &quot;All medicines&quot; above.
        </p>
      ) : null}

      {data ? (
        <Card>
          <CardContent className="overflow-x-auto p-4">
            <pre className="font-mono text-xs leading-5">{data.lines.join('\n')}</pre>
          </CardContent>
        </Card>
      ) : null}
    </div>
  );
}
