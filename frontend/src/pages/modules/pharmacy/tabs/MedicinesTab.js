import React, { useEffect, useState, useCallback, useMemo, useRef } from 'react';
import axios from 'axios';
import { Card, CardContent, CardHeader, CardTitle } from '../../../../components/ui/card';
import { Button } from '../../../../components/ui/button';
import { Input } from '../../../../components/ui/input';
import { TablePager, usePageSize } from '../../../../components/ui/table-pager';
import { Badge } from '../../../../components/ui/badge';
import { Select, SelectContent, SelectItem, SelectTrigger, SelectValue } from '../../../../components/ui/select';
import { useToast } from '../../../../hooks/use-toast';
import { Plus, Pencil, Trash2, RefreshCw, Search, Upload, Download, Loader2, ChevronDown, FileSpreadsheet, List, BarChart3 } from 'lucide-react';
import MedicineInsightsDialog from '../../../../components/pharmacy/MedicineInsightsDialog';
import { usePharmacyPermissions } from '../../../../hooks/usePharmacyPermissions';
import PharmacyImportDialog, { downloadPharmacyBlob, importPhaseText } from '../../../../components/pharmacy/PharmacyImportDialog';
import MappedImportDialog, { MEDICINE_MAP_FIELDS } from '../../../../components/pharmacy/MappedImportDialog';
import {
  DropdownMenu, DropdownMenuContent, DropdownMenuItem, DropdownMenuTrigger,
} from '../../../../components/ui/dropdown-menu';
import PharmacyFormDialog from '../../../../components/pharmacy/PharmacyFormDialog';
import { errMsg } from '../../PharmacyModule';
import { usePharmacyMedicineMasters } from '../../../../hooks/usePharmacyMedicineMasters';
import MedicineFormFields, {
  EMPTY_MEDICINE_FORM,
  MEDICINE_FORM_STEPS,
  medicineBasicBlockReason,
  medicineCodeFromName,
  medicineStepCanProceed,
  prepareMedicinePayload,
} from '../../../../components/pharmacy/MedicineFormFields';
import { costPcsFromMrp, formatMoney } from '../../../../utils/pharmacyUnits';

export default function MedicinesTab() {
  const { toast } = useToast();
  const [rows, setRows] = useState([]);
  const [pageSize, setPageSize] = usePageSize('pharmacy_medicines_page_size');
  const [searchText, setSearchText] = useState('');
  const [search, setSearch] = useState('');
  const [page, setPage] = useState(0);
  const [total, setTotal] = useState(0);
  const [scheduleFilter, setScheduleFilter] = useState('');
  const [categoryFilter, setCategoryFilter] = useState('');
  const [loading, setLoading] = useState(false);
  const [open, setOpen] = useState(false);
  const [templateImportOpen, setTemplateImportOpen] = useState(false);
  const [mappedImportOpen, setMappedImportOpen] = useState(false);
  const [exporting, setExporting] = useState(false);
  const [editing, setEditing] = useState(null);
  const [form, setForm] = useState(EMPTY_MEDICINE_FORM);
  const [activeStep, setActiveStep] = useState(0);
  const [saving, setSaving] = useState(false);
  const [insightsFor, setInsightsFor] = useState(null);
  const [activeJob, setActiveJob] = useState(null);
  const [dismissedJobId, setDismissedJobId] = useState(null);
  const templateOpenRef = useRef(false);
  const mappedOpenRef = useRef(false);
  const wasJobRunning = useRef(false);
  templateOpenRef.current = templateImportOpen;
  mappedOpenRef.current = mappedImportOpen;
  const { hasPerm } = usePharmacyPermissions();
  const canViewInsights = hasPerm('view_reports');

  const { masters, setMasters, reload: loadMasters } = usePharmacyMedicineMasters(true);
  const { categories } = masters;

  useEffect(() => {
    if (searchText.trim() === search) return undefined;
    const timer = setTimeout(() => { setSearch(searchText.trim()); setPage(0); }, 300);
    return () => clearTimeout(timer);
  }, [searchText, search]);

  const requestRef = useRef(null);
  const tableRef = useRef(null);
  useEffect(() => () => requestRef.current?.abort(), []);

  const load = useCallback(async () => {
    // Only the newest request may fill the table.
    requestRef.current?.abort();
    const request = new AbortController();
    requestRef.current = request;
    setLoading(true);
    try {
      const params = {
        include_hidden: true,
        active_only: true,
        limit: pageSize,
        offset: page * pageSize,
      };
      if (search) params.search = search;
      if (scheduleFilter) params.schedule = scheduleFilter;
      if (categoryFilter) params.category_id = categoryFilter;
      const r = await axios.get('/api/pharmacy/medicines', { params, signal: request.signal });
      const list = r.data || [];
      const count = Number(r.headers['x-total-count']) || 0;
      if (list.length === 0 && page > 0 && count > 0) {
        // The last row of the last page was deleted: step back.
        setPage(Math.ceil(count / pageSize) - 1);
        return;
      }
      setRows(list);
      setTotal(count);
    } catch (e) {
      if (axios.isCancel(e)) return;
      toast({ variant: 'destructive', title: 'Failed to load medicines', description: errMsg(e) });
    } finally { if (requestRef.current === request) setLoading(false); }
  }, [search, scheduleFilter, categoryFilter, page, pageSize, toast]);

  useEffect(() => { loadMasters(); }, [loadMasters]);
  useEffect(() => { load(); }, [load]);

  const loadRef = useRef(load);
  const mastersRef = useRef(loadMasters);
  loadRef.current = load;
  mastersRef.current = loadMasters;

  useEffect(() => {
    let stop = false;
    let timer;
    const tick = async () => {
      try {
        const res = await axios.get('/api/pharmacy/medicines/import/jobs/active', { timeout: 30000 });
        if (stop) return;
        const job = res.data;
        const running = !!(job?.background && (job.job_status === 'queued' || job.job_status === 'running'));
        setActiveJob(job?.background && job.job_id ? job : null);
        if (wasJobRunning.current && !running) {
          if (job?.job_status === 'completed' && !job.dry_run) {
            loadRef.current();
            mastersRef.current();
          }
          const dialogOpen = templateOpenRef.current || mappedOpenRef.current;
          if (!dialogOpen && job?.job_status === 'completed') {
            toast({
              title: job.dry_run ? 'Medicine file checked' : 'Medicine import finished',
              description: `${job.created || 0} new, ${job.updated || 0} updated, ${job.skipped || 0} skipped`,
            });
          } else if (!dialogOpen && job?.job_status === 'failed') {
            toast({
              variant: 'destructive',
              title: 'Medicine import failed',
              description: typeof job.message === 'string' ? job.message : 'Import failed',
            });
          }
        }
        wasJobRunning.current = running;
        if (running && !stop) timer = setTimeout(tick, 1500);
      } catch (err) {
        const status = err.response?.status;
        if (stop || status === 401 || status === 403) return;
        timer = setTimeout(tick, 4000);
      }
    };
    tick();
    return () => { stop = true; clearTimeout(timer); };
  }, [toast]);

  const openCreate = () => {
    setEditing(null);
    setForm(EMPTY_MEDICINE_FORM);
    setActiveStep(0);
    setOpen(true);
  };
  const openEdit = (row) => {
    const merged = { ...EMPTY_MEDICINE_FORM, ...row };
    ['unit_price', 'mrp', 'purchase_rate', 'rate_a', 'rate_b', 'cost_pcs',
      'default_discount_pct', 'item_discount_pct', 'min_qty', 'max_qty', 'reorder_qty'].forEach((k) => {
      if (merged[k] === 0) merged[k] = '';
    });
    merged.cost_pcs = costPcsFromMrp(merged);
    setEditing(row);
    setForm(merged);
    setActiveStep(0);
    setOpen(true);
  };

  const steps = useMemo(
    () => MEDICINE_FORM_STEPS.map((s, i) => ({ ...s, completed: i < activeStep })),
    [activeStep],
  );

  const handleNext = () => {
    if (!medicineStepCanProceed(form, activeStep)) {
      toast({ variant: 'destructive', title: medicineBasicBlockReason(form) || 'Name and company are required' });
      return;
    }
    setActiveStep((s) => Math.min(s + 1, MEDICINE_FORM_STEPS.length - 1));
  };

  const save = async () => {
    if (!medicineStepCanProceed(form, 0)) {
      toast({ variant: 'destructive', title: medicineBasicBlockReason(form) || 'Name and company are required' });
      setActiveStep(0);
      return;
    }
    const code = (form.medicine_code || '').trim().toLowerCase();
    const autoCode = medicineCodeFromName(form.name).toLowerCase();
    const codeTaken = code !== autoCode && rows.some(
      (m) => m.is_active && m.medicine_code?.trim().toLowerCase() === code
        && (!editing || m.id !== editing.id),
    );
    if (codeTaken) {
      toast({ variant: 'destructive', title: 'Medicine code already exists' });
      setActiveStep(0);
      return;
    }
    setSaving(true);
    try {
      const payload = prepareMedicinePayload(form);
      if (editing) {
        await axios.put(`/api/pharmacy/medicines/${editing.id}`, payload);
        toast({ title: 'Medicine updated' });
      } else {
        await axios.post('/api/pharmacy/medicines', payload);
        toast({ title: 'Medicine created' });
      }
      setOpen(false); load();
    } catch (e) {
      toast({ variant: 'destructive', title: 'Save failed', description: errMsg(e) });
    } finally {
      setSaving(false);
    }
  };

  const remove = async (row) => {
    const permanent = !row.is_active;
    const msg = permanent
      ? `Permanently delete ${row.name}? This removes it from the catalog and cannot be undone.`
      : `Delete ${row.name}? It will be hidden from the catalog (can be permanently purged later).`;
    if (!window.confirm(msg)) return;
    try {
      await axios.delete(`/api/pharmacy/medicines/${row.id}`, {
        params: permanent ? { permanent: true } : undefined,
      });
      toast({ title: permanent ? 'Permanently deleted' : 'Deleted' });
      load();
    } catch (e) {
      toast({ variant: 'destructive', title: 'Delete failed', description: errMsg(e) });
    }
  };

  const handleExport = async () => {
    setExporting(true);
    try {
      await downloadPharmacyBlob('/api/pharmacy/medicines/export/xlsx', 'medicines_export.xlsx', toast);
      toast({ title: 'Medicines exported' });
    } catch {
      /* toast already shown */
    } finally {
      setExporting(false);
    }
  };

  const goToPage = (next) => {
    setPage(next);
    tableRef.current?.scrollIntoView({ block: 'nearest' });
  };
  const pager = total > 0 ? (
    <TablePager
      page={page}
      pageSize={pageSize}
      total={total}
      loading={loading}
      noun="medicines"
      onPage={goToPage}
      onPageSize={(size, next) => { setPageSize(size); goToPage(next); }}
    />
  ) : null;

  return (
    <Card>
      <CardHeader>
        <CardTitle className="flex items-center justify-between flex-wrap gap-2">
          <span>Medicines ({total.toLocaleString()})</span>
          <div className="flex flex-wrap gap-2 items-center">
            <div className="relative">
              <Search className="absolute left-2 top-2.5 h-4 w-4 text-gray-400" />
              <Input className="pl-8 h-8 w-56" placeholder="Search name / code / barcode…"
                value={searchText} onChange={e => setSearchText(e.target.value)} />
            </div>
            <Select value={scheduleFilter || 'any'} onValueChange={v => { setScheduleFilter(v === 'any' ? '' : v); setPage(0); }}>
              <SelectTrigger className="w-40 h-8"><SelectValue placeholder="Any schedule" /></SelectTrigger>
              <SelectContent>
                <SelectItem value="any">Any schedule</SelectItem>
                <SelectItem value="h">Schedule H</SelectItem>
                <SelectItem value="h1">Schedule H1</SelectItem>
                <SelectItem value="narcotic">Narcotic</SelectItem>
                <SelectItem value="tramadol">Tramadol</SelectItem>
                <SelectItem value="controlled">Controlled</SelectItem>
              </SelectContent>
            </Select>
            <Select value={categoryFilter ? String(categoryFilter) : 'any'} onValueChange={v => { setCategoryFilter(v === 'any' ? '' : Number(v)); setPage(0); }}>
              <SelectTrigger className="w-40 h-8"><SelectValue placeholder="Any category" /></SelectTrigger>
              <SelectContent>
                <SelectItem value="any">Any category</SelectItem>
                {categories.map(c => <SelectItem key={c.id} value={String(c.id)}>{c.name}</SelectItem>)}
              </SelectContent>
            </Select>
            <Button size="sm" variant="outline" onClick={load}><RefreshCw className="h-3 w-3" /></Button>
            <DropdownMenu>
              <DropdownMenuTrigger asChild>
                <Button size="sm" variant="outline">
                  <Upload className="h-3 w-3 mr-1" /> Import
                  <ChevronDown className="h-3 w-3 ml-1" />
                </Button>
              </DropdownMenuTrigger>
              <DropdownMenuContent align="end" className="w-72">
                <DropdownMenuItem
                  className="items-start gap-2 py-2"
                  onSelect={() => setTemplateImportOpen(true)}
                >
                  <FileSpreadsheet className="h-4 w-4 mt-0.5 text-indigo-500 shrink-0" />
                  <div>
                    <div className="font-medium">ERP template</div>
                    <div className="text-[11px] text-muted-foreground leading-snug">
                      Download our Excel, fill named columns, then preview and import. Large files keep running if you close the window.
                    </div>
                  </div>
                </DropdownMenuItem>
                <DropdownMenuItem
                  className="items-start gap-2 py-2"
                  onSelect={() => setMappedImportOpen(true)}
                >
                  <List className="h-4 w-4 mt-0.5 text-indigo-500 shrink-0" />
                  <div>
                    <div className="font-medium">Vendor file</div>
                    <div className="text-[11px] text-muted-foreground leading-snug">
                      Map columns from a supplier catalog, then import. Large files keep running if you close the window.
                    </div>
                  </div>
                </DropdownMenuItem>
              </DropdownMenuContent>
            </DropdownMenu>
            <Button size="sm" variant="outline" onClick={handleExport} disabled={exporting}>
              {exporting ? <Loader2 className="h-3 w-3 mr-1 animate-spin" /> : <Download className="h-3 w-3 mr-1" />}
              Export
            </Button>
            <Button size="sm" onClick={openCreate}><Plus className="h-3 w-3 mr-1" /> New</Button>
          </div>
        </CardTitle>
      </CardHeader>

      <CardContent>
        {activeJob?.job_id && activeJob.job_id !== dismissedJobId && (
          <MedicineImportBanner
            job={activeJob}
            onDismiss={() => setDismissedJobId(activeJob.job_id)}
          />
        )}
        {loading && rows.length === 0 ? (
          <p className="text-center py-6 text-gray-500 text-sm">Loading…</p>
        ) : rows.length === 0 ? (
          <p className="text-center py-6 text-gray-500 text-sm">{search || scheduleFilter || categoryFilter ? 'No matching medicines' : 'No medicines yet'}</p>
        ) : (
          <div ref={tableRef} className="scroll-mt-4">
          {pager}
          <div className={`overflow-x-auto ${loading ? 'opacity-50 transition-opacity' : ''}`} aria-busy={loading}>
            <table className="w-full text-sm">
              <thead>
                <tr className="border-b text-left text-gray-600">
                  <th className="py-2 pr-4">Code</th>
                  <th className="py-2 pr-4">Name</th>
                  <th className="py-2 pr-4">Strength</th>
                  <th className="py-2 pr-4">MRP / Rate A</th>
                  <th className="py-2 pr-4">Flags</th>
                  <th className="py-2 pr-4">Status</th>
                  <th className="py-2 text-right">Actions</th>
                </tr>
              </thead>
              <tbody>
                {rows.map(m => (
                  <tr key={m.id} className="border-b hover:bg-gray-50">
                    <td className="py-2 pr-4 font-mono text-xs">{m.medicine_code}</td>
                    <td className="py-2 pr-4">
                      {canViewInsights ? (
                        <button
                          type="button"
                          className="font-medium text-left hover:text-indigo-700 hover:underline"
                          title="View sales, purchase and margin insights"
                          onClick={() => setInsightsFor(m)}
                        >
                          {m.name}
                        </button>
                      ) : (
                        <div className="font-medium">{m.name}</div>
                      )}
                      {m.generic_name && <div className="text-xs text-gray-500">{m.generic_name}</div>}
                    </td>
                    <td className="py-2 pr-4 text-xs">{m.dosage_form} {m.strength}</td>
                    <td className="py-2 pr-4 text-xs">₹{formatMoney(m.mrp)} / ₹{formatMoney(m.rate_a || m.unit_price)}</td>
                    <td className="py-2 pr-4">
                      <div className="flex flex-wrap gap-1">
                        {m.is_narcotic && <Badge variant="outline" className="text-[10px] text-red-700">NARC</Badge>}
                        {m.is_schedule_h && <Badge variant="outline" className="text-[10px]">H</Badge>}
                        {m.is_schedule_h1 && <Badge variant="outline" className="text-[10px] text-orange-700">H1</Badge>}
                        {m.is_tramadol && <Badge variant="outline" className="text-[10px]">TRAM</Badge>}
                        {m.is_high_alert && <Badge variant="outline" className="text-[10px] text-yellow-700">HIGH</Badge>}
                      </div>
                    </td>
                    <td className="py-2 pr-4">
                      {!m.is_active && <Badge variant="outline" className="text-xs text-gray-400">Deleted</Badge>}
                      {m.is_active && m.is_hidden && <Badge variant="outline" className="text-xs text-gray-500">Hidden</Badge>}
                      {m.is_active && !m.is_hidden && <Badge variant="outline" className="text-xs">Active</Badge>}
                    </td>
                    <td className="py-2 text-right whitespace-nowrap">
                      {canViewInsights && (
                        <Button size="sm" variant="ghost" title="Insights — sales, purchases, margin, stock"
                          onClick={() => setInsightsFor(m)}><BarChart3 className="h-3 w-3 text-indigo-600" /></Button>
                      )}
                      {m.is_active && (
                        <Button size="sm" variant="ghost" title="Edit"
                          onClick={() => openEdit(m)}><Pencil className="h-3 w-3" /></Button>
                      )}
                      <Button
                        size="sm"
                        variant="ghost"
                        title={m.is_active ? 'Delete' : 'Permanently delete'}
                        onClick={() => remove(m)}
                      >
                        <Trash2 className="h-3 w-3 text-red-500" />
                      </Button>
                    </td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
          {pager}
          </div>
        )}
      </CardContent>

      <PharmacyImportDialog
        open={templateImportOpen}
        onOpenChange={setTemplateImportOpen}
        onImported={() => { load(); loadMasters(); }}
        title="Import Medicines — ERP template"
        entityLabel="medicines"
        importUrl="/api/pharmacy/medicines/import"
        templateUrl="/api/pharmacy/medicines/import/template"
        exportUrl="/api/pharmacy/medicines/export/xlsx"
        jobStatusBase="/api/pharmacy/medicines/import/jobs"
        duplicateLabel="If a medicine code already exists:"
        helpText="Fill the medicines sheet with medicine_code, name, category, and pricing fields. Related masters (category, company, salt, HSN, rack, UoM) are matched by code or name and created if missing. A short file finishes in this window. A large catalog runs in the background — you can close this window and the list keeps the status."
      />

      <MappedImportDialog
        open={mappedImportOpen}
        onOpenChange={setMappedImportOpen}
        onImported={() => { load(); loadMasters(); }}
        title="Import Medicines — vendor file"
        entityLabel="medicines"
        inspectUrl="/api/pharmacy/medicines/import/inspect"
        importUrl="/api/pharmacy/medicines/import"
        templateUrl="/api/pharmacy/medicines/import/template"
        mappingsUrl="/api/pharmacy/medicines/import/mappings"
        mapFields={MEDICINE_MAP_FIELDS}
        jobStatusBase="/api/pharmacy/medicines/import/jobs"
        showDuplicateSelect
        detailsHelp="Upload a vendor catalog. Map columns on the next steps. Category, company, salt, rack, UoM, and HSN are created automatically when the mapped values are new."
        importHelp="Preview the catalog rows, then import. Existing medicine codes are skipped or updated based on your choice. A large file runs in the background and keeps going if you close this window."
      />

      <MedicineInsightsDialog
        open={!!insightsFor}
        onOpenChange={(v) => { if (!v) setInsightsFor(null); }}
        medicine={insightsFor}
      />

      <PharmacyFormDialog
        open={open}
        onOpenChange={setOpen}
        title={editing ? `Edit Medicine — ${editing.name}` : 'New Medicine'}
        steps={steps}
        activeStep={activeStep}
        onStepChange={setActiveStep}
        onNext={handleNext}
        onSave={save}
        saving={saving}
        canProceed={activeStep !== 0 || medicineStepCanProceed(form, 0)}
        saveLabel={editing ? 'Save' : 'Create'}
      >
        <MedicineFormFields
          form={form}
          onChange={setForm}
          masters={masters}
          onMastersChange={setMasters}
          activeStep={activeStep}
          medicineId={editing?.id}
        />
      </PharmacyFormDialog>
    </Card>
  );
}

function MedicineImportBanner({ job, onDismiss }) {
  const running = job.job_status === 'queued' || job.job_status === 'running';
  const failed = job.job_status === 'failed';
  const tone = failed
    ? 'border-red-200 bg-red-50 text-red-800'
    : running
      ? 'border-indigo-200 bg-indigo-50 text-indigo-900'
      : 'border-emerald-200 bg-emerald-50 text-emerald-800';
  const total = job.total_rows || 0;
  const done = job.processed || 0;
  const pct = total > 0 ? Math.min(100, Math.round((done / total) * 100)) : (running ? 8 : 100);
  const finished = job.dry_run
    ? `File check finished: ${job.created || 0} new, ${job.updated || 0} to update, ${job.skipped || 0} skipped`
    : `Import finished: ${job.created || 0} new, ${job.updated || 0} updated, ${job.skipped || 0} skipped`;
  return (
    <div className={`mb-3 rounded-lg border px-3 py-2 text-sm ${tone}`}>
      <div className="flex items-start gap-2">
        {running && <Loader2 className="h-4 w-4 mt-0.5 animate-spin shrink-0" />}
        <div className="min-w-0 flex-1">
          <div>
            {running
              ? (importPhaseText(job) || (job.dry_run ? 'Checking the medicine file' : 'Importing medicines'))
              : failed
                ? (job.message || 'Medicine import failed')
                : finished}
          </div>
          {running && (
            <div className="mt-2 h-1.5 rounded bg-white/70">
              <div className="h-1.5 rounded bg-indigo-500 transition-all" style={{ width: `${pct}%` }} />
            </div>
          )}
          {running && (
            <p className="mt-1 text-[11px] opacity-80">You can leave this page. The import keeps running.</p>
          )}
        </div>
        {!running && (
          <button type="button" className="text-xs underline opacity-70" onClick={onDismiss}>
            Dismiss
          </button>
        )}
      </div>
    </div>
  );
}
