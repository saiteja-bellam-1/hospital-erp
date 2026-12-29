import React, { useCallback, useEffect, useState } from 'react';
import axios from 'axios';
import { Ban, Copy, Loader2, Printer } from 'lucide-react';
import { Badge } from '../ui/badge';
import { Button } from '../ui/button';
import { Card, CardContent } from '../ui/card';
import { Dialog, DialogContent, DialogDescription, DialogFooter, DialogHeader, DialogTitle } from '../ui/dialog';
import { Input } from '../ui/input';
import { Label } from '../ui/label';
import { Select, SelectContent, SelectItem, SelectTrigger, SelectValue } from '../ui/select';
import { TablePager, usePageSize } from '../ui/table-pager';
import { useToast } from '../../hooks/use-toast';
import { printPdfFromUrl } from '../../utils/printPdf';
import { apiErrorText } from './apiErrorText';

const ALL = 'all';
const NO_FILTERS = { search: '', type: ALL, from: '', to: '' };

const showDate = (iso) => iso.slice(0, 10).split('-').reverse().join('/');
const showTime = (iso) => new Date(iso).toLocaleTimeString([], { hour: '2-digit', minute: '2-digit' });

/** Register of issued certificates: find, reprint, copy, cancel. */
export default function IssuedCertificates({ types, onCopy }) {
  const { toast } = useToast();
  const [filters, setFilters] = useState(NO_FILTERS);
  const [query, setQuery] = useState(NO_FILTERS);
  const [page, setPage] = useState(0);
  const [pageSize, setPageSize] = usePageSize('kthealth.certificates.pageSize');
  const [data, setData] = useState({ total: 0, items: [] });
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState('');
  const [busyId, setBusyId] = useState(null);
  const [cancelling, setCancelling] = useState(null);
  const [reason, setReason] = useState('');
  const [saving, setSaving] = useState(false);
  const [reload, setReload] = useState(0);

  useEffect(() => {
    if (filters === query) return undefined;
    const timer = setTimeout(() => { setQuery(filters); setPage(0); }, 300);
    return () => clearTimeout(timer);
  }, [filters, query]);

  useEffect(() => {
    const controller = new AbortController();
    setLoading(true);
    axios.get('/api/certificates', {
      signal: controller.signal,
      params: {
        search: query.search || undefined,
        certificate_type: query.type === ALL ? undefined : query.type,
        date_from: query.from || undefined,
        date_to: query.to || undefined,
        offset: page * pageSize,
        limit: pageSize,
      },
    }).then((res) => {
      setData(res.data);
      setError('');
      setLoading(false);
    }).catch((err) => {
      if (axios.isCancel(err)) return;
      setError(apiErrorText(err, 'Could not load the issued certificates.'));
      setLoading(false);
    });
    return () => controller.abort();
  }, [query, page, pageSize, reload]);

  const print = useCallback(async (row) => {
    setBusyId(row.id);
    await printPdfFromUrl(`/api/certificates/${row.id}/pdf`, {
      title: `${row.name} ${row.certificate_number}`, filename: `${row.certificate_number}.pdf`,
      onError: (message) => toast({ variant: 'destructive', title: 'Print failed', description: message }),
    });
    setBusyId(null);
  }, [toast]);

  const copy = async (row) => {
    setBusyId(row.id);
    try {
      const res = await axios.get(`/api/certificates/${row.id}`);
      onCopy(res.data);
    } catch (err) {
      toast({ variant: 'destructive', title: 'Could not open it', description: apiErrorText(err, 'Try again.') });
      setBusyId(null);
    }
  };

  const cancel = async (e) => {
    e.preventDefault();
    setSaving(true);
    try {
      await axios.post(`/api/certificates/${cancelling.id}/cancel`, { reason });
      toast({ title: `${cancelling.certificate_number} cancelled` });
      setCancelling(null);
      setReload((n) => n + 1);
    } catch (err) {
      toast({ variant: 'destructive', title: 'Not cancelled', description: apiErrorText(err, 'Try again.') });
    } finally {
      setSaving(false);
    }
  };

  const set = (key) => (value) => setFilters({ ...filters, [key]: value });
  const filtered = Object.keys(NO_FILTERS).some((k) => query[k] !== NO_FILTERS[k]);

  return (
    <div className="space-y-4">
      <div className="flex flex-wrap items-end gap-3">
        <div className="w-full sm:w-72">
          <Label htmlFor="cert_search">Search</Label>
          <Input id="cert_search" className="mt-1 h-9" placeholder="Number, patient, MRN or phone" value={filters.search}
            onChange={(e) => set('search')(e.target.value)} />
        </div>
        <div className="w-full sm:w-64">
          <Label htmlFor="cert_type">Form</Label>
          <Select value={filters.type} onValueChange={set('type')}>
            <SelectTrigger id="cert_type" className="mt-1 h-9"><SelectValue /></SelectTrigger>
            <SelectContent>
              <SelectItem value={ALL}>All forms</SelectItem>
              {types.map((t) => <SelectItem key={t.key} value={t.key}>{t.name}</SelectItem>)}
            </SelectContent>
          </Select>
        </div>
        <div>
          <Label htmlFor="cert_from">Issued from</Label>
          <Input id="cert_from" type="date" className="mt-1 h-9 w-40" value={filters.from}
            onChange={(e) => set('from')(e.target.value)} />
        </div>
        <div>
          <Label htmlFor="cert_to">To</Label>
          <Input id="cert_to" type="date" className="mt-1 h-9 w-40" value={filters.to}
            onChange={(e) => set('to')(e.target.value)} />
        </div>
        {filtered && (
          <Button type="button" variant="ghost" className="h-9" onClick={() => setFilters(NO_FILTERS)}>Clear</Button>
        )}
        {loading && <Loader2 className="mb-2 h-5 w-5 animate-spin text-gray-400" aria-label="Loading" />}
      </div>

      {error && <p role="alert" className="text-sm text-red-700">{error}</p>}

      {!loading && !error && data.total === 0 && (
        <p className="py-8 text-center text-sm text-gray-600">
          {filtered ? 'No certificates match these filters.' : 'Nothing issued yet. Certificates you issue are listed here.'}
        </p>
      )}

      {data.items.length > 0 && (
        <Card>
          <CardContent className="overflow-x-auto p-0">
            <table className="w-full text-sm">
              <thead className="border-b bg-gray-50 text-left text-gray-600">
                <tr>
                  {['Number', 'Form', 'Patient', 'Doctor', 'Issued'].map((h) => (
                    <th key={h} className="px-3 py-2 font-medium">{h}</th>
                  ))}
                  <th className="px-3 py-2"><span className="sr-only">Actions</span></th>
                </tr>
              </thead>
              <tbody>
                {data.items.map((row) => (
                  <tr key={row.id} className="border-b align-top last:border-0">
                    <td className="whitespace-nowrap px-3 py-2 font-medium tabular-nums">
                      {row.certificate_number}
                      {row.cancelled_at && <div><Badge variant="destructive" className="mt-1">Cancelled</Badge></div>}
                    </td>
                    <td className="px-3 py-2">
                      {row.name}
                      {row.cancelled_at && (
                        <div className="text-xs text-gray-600">{row.cancel_reason} ({row.cancelled_by})</div>
                      )}
                    </td>
                    <td className="px-3 py-2">
                      {row.patient_name}
                      <div className="text-xs text-gray-600">{[row.mrn, row.phone].filter(Boolean).join(' · ')}</div>
                    </td>
                    <td className="px-3 py-2">{row.doctor_name || '—'}</td>
                    <td className="whitespace-nowrap px-3 py-2">
                      {showDate(row.issued_at)} {showTime(row.issued_at)}
                      <div className="text-xs text-gray-600">{row.issued_by}</div>
                    </td>
                    <td className="whitespace-nowrap px-3 py-2 text-right">
                      <Button type="button" size="sm" variant="outline" disabled={busyId === row.id} onClick={() => print(row)}>
                        <Printer className="mr-1 h-4 w-4" /> Print
                      </Button>
                      <Button type="button" size="sm" variant="ghost" disabled={busyId === row.id} onClick={() => copy(row)}
                        title="Start a new one with the same details">
                        <Copy className="mr-1 h-4 w-4" /> Copy
                      </Button>
                      {!row.cancelled_at && (
                        <Button type="button" size="sm" variant="ghost" className="text-red-700"
                          onClick={() => { setReason(''); setCancelling(row); }}>
                          <Ban className="mr-1 h-4 w-4" /> Cancel
                        </Button>
                      )}
                    </td>
                  </tr>
                ))}
              </tbody>
            </table>
          </CardContent>
        </Card>
      )}
      {data.total > 0 && (
        <TablePager page={page} pageSize={pageSize} total={data.total} loading={loading} noun="issued"
          onPage={setPage} onPageSize={(size, nextPage) => { setPageSize(size); setPage(nextPage); }} />
      )}

      <Dialog open={Boolean(cancelling)} onOpenChange={(open) => { if (!open && !saving) setCancelling(null); }}>
        <DialogContent className="max-w-md">
          <form onSubmit={cancel} className="space-y-4">
            <DialogHeader>
              <DialogTitle>Cancel {cancelling?.certificate_number}?</DialogTitle>
              <DialogDescription>
                It stays in the list and prints with CANCELLED across it. This cannot be undone.
              </DialogDescription>
            </DialogHeader>
            <div>
              <Label htmlFor="cert_reason">Reason</Label>
              <Input id="cert_reason" className="mt-1" maxLength={300} value={reason} autoFocus
                onChange={(e) => setReason(e.target.value)} />
            </div>
            <DialogFooter>
              <Button type="button" variant="outline" disabled={saving} onClick={() => setCancelling(null)}>Keep it</Button>
              <Button type="submit" variant="destructive" disabled={saving || reason.trim().length < 3}>
                {saving && <Loader2 className="mr-2 h-4 w-4 animate-spin" />} Cancel certificate
              </Button>
            </DialogFooter>
          </form>
        </DialogContent>
      </Dialog>
    </div>
  );
}
