import React, { useCallback, useEffect, useState } from 'react';
import axios from 'axios';
import { useNavigate, useSearchParams } from 'react-router-dom';
import { Card, CardContent, CardHeader, CardTitle } from '../../../../components/ui/card';
import { Button } from '../../../../components/ui/button';
import { Badge } from '../../../../components/ui/badge';
import { Input } from '../../../../components/ui/input';
import { Label } from '../../../../components/ui/label';
import { Textarea } from '../../../../components/ui/textarea';
import { Dialog, DialogContent, DialogHeader, DialogTitle, DialogFooter } from '../../../../components/ui/dialog';
import { useToast } from '../../../../hooks/use-toast';
import { Plus, RefreshCw, Ban, Printer, Pencil, Upload, RotateCcw } from 'lucide-react';
import { errMsg } from '../../PharmacyModule';
import PdfPreviewDialog from '../../../../components/PdfPreviewDialog';
import CollectPaymentDialog from '../../../../components/billing/CollectPaymentDialog';
import MappedImportDialog, { SALE_MAP_FIELDS } from '../../../../components/pharmacy/MappedImportDialog';
import { usePharmacyStore } from '../../../../contexts/PharmacyStoreContext';
import { usePharmacyPermissions } from '../../../../hooks/usePharmacyPermissions';

export default function SalesTab() {
  const { toast } = useToast();
  const navigate = useNavigate();
  const [searchParams] = useSearchParams();
  const { storeParams } = usePharmacyStore();
  const { hasPerm } = usePharmacyPermissions();
  const showMargin = hasPerm('view_reports');
  const [rows, setRows] = useState([]);
  const [loading, setLoading] = useState(false);
  const [search, setSearch] = useState('');
  const [voidOpen, setVoidOpen] = useState(false);
  const [voidTarget, setVoidTarget] = useState(null);
  const [voidReason, setVoidReason] = useState('');
  const [previewSaleId, setPreviewSaleId] = useState(null);
  const [importOpen, setImportOpen] = useState(false);
  const [collectSale, setCollectSale] = useState(null);

  const dateFrom = searchParams.get('date_from') || '';
  const dateTo = searchParams.get('date_to') || '';
  const billingMode = searchParams.get('billing_mode') || '';

  const load = useCallback(async () => {
    setLoading(true);
    try {
      const params = { ...storeParams };
      if (search) params.search = search;
      if (dateFrom) params.date_from = dateFrom;
      if (dateTo) params.date_to = dateTo;
      if (billingMode) params.billing_mode = billingMode;
      const r = await axios.get('/api/pharmacy/sales', { params });
      setRows(r.data || []);
    } catch { /* ignore */ }
    finally { setLoading(false); }
  }, [search, storeParams, dateFrom, dateTo, billingMode]);
  useEffect(() => { load(); }, [load]);

  const submitVoid = async () => {
    try {
      await axios.post(`/api/pharmacy/sales/${voidTarget.id}/void`, { reason: voidReason });
      toast({ title: 'Sale voided' });
      setVoidOpen(false); load();
    } catch (e) {
      toast({ variant: 'destructive', title: 'Void failed', description: errMsg(e) });
    }
  };

  return (
    <Card>
      <CardHeader>
        <CardTitle className="flex flex-wrap justify-between items-center gap-2">
          <span>
            Sales ({rows.length})
            {(dateFrom || dateTo || billingMode) && (
              <span className="ml-2 text-xs font-normal text-gray-500">
                {dateFrom || dateTo ? `· ${dateFrom || '…'} → ${dateTo || '…'}` : ''}
                {billingMode === 'cash_at_pharmacy' ? ' · POS' : ''}
                {billingMode === 'inpatient_bill' ? ' · Inpatient' : ''}
              </span>
            )}
          </span>
          <div className="flex gap-2 items-center">
            <Input className="h-8 w-56" placeholder="Search sale # / patient / doctor…"
              value={search} onChange={e => setSearch(e.target.value)}
              onKeyDown={e => { if (e.key === 'Enter') { e.preventDefault(); load(); } }}
              data-nav-skip />
            <Button size="sm" variant="outline" onClick={load}><RefreshCw className="h-3 w-3" /></Button>
            {hasPerm('create_sale') && (
              <Button size="sm" variant="outline" onClick={() => setImportOpen(true)}>
                <Upload className="h-3 w-3 mr-1" /> Import
              </Button>
            )}
            <Button size="sm" onClick={() => navigate('/dashboard/pharmacy/sales-counter')}>
              <Plus className="h-3 w-3 mr-1" /> Sales Counter
            </Button>
          </div>
        </CardTitle>
      </CardHeader>
      <CardContent>
        {loading ? <p className="text-center py-6 text-sm text-gray-500">Loading…</p>
          : rows.length === 0 ? <p className="text-center py-6 text-sm text-gray-500">No sales yet</p>
          : (
            <table className="w-full text-sm">
              <thead><tr className="border-b text-left text-gray-600">
                <th className="py-2 pr-4">Sale #</th><th className="py-2 pr-4">Date</th>
                <th className="py-2 pr-4">Patient</th><th className="py-2 pr-4">Doctor</th>
                <th className="py-2 pr-4">Payment</th><th className="py-2 pr-4">Items</th>
                <th className="py-2 pr-4">Total</th>
                {showMargin && (
                  <th className="py-2 pr-4 text-right" title="Sale value excluding GST, less cost, before any later return">Margin</th>
                )}
                <th className="py-2 pr-4">Status</th>
                <th className="py-2 text-right">Actions</th>
              </tr></thead>
              <tbody>
                {rows.map(s => (
                  <tr key={s.id} className="border-b hover:bg-gray-50">
                    <td className="py-2 pr-4 font-mono text-xs">{s.sale_number}</td>
                    <td className="py-2 pr-4 text-xs">{new Date(s.sale_date).toLocaleString()}</td>
                    <td className="py-2 pr-4">
                      <div>{s.patient_name || '—'}</div>
                      {s.patient_phone && <div className="text-xs text-gray-500">{s.patient_phone}</div>}
                    </td>
                    <td className="py-2 pr-4 text-xs">{s.doctor_name || '—'}</td>
                    <td className="py-2 pr-4 text-xs">
                      {s.payment_state === 'partial' ? 'part paid' : s.payment_type}
                    </td>
                    <td className="py-2 pr-4">{s.items?.length || 0}</td>
                    <td className="py-2 pr-4 font-medium">
                      ₹{s.grand_total?.toFixed(2)}
                      {s.status === 'completed' && s.billing_mode !== 'inpatient_bill' && Number(s.balance_due) > 0 && (
                        <p className="text-[10px] font-normal text-amber-700">Due ₹{Number(s.balance_due).toFixed(2)}</p>
                      )}
                    </td>
                    {showMargin && (
                      <td className="py-2 pr-4 text-right whitespace-nowrap tabular-nums">
                        {s.margin_amount == null ? '—' : s.margin_cost_missing ? (
                          <span className="text-xs text-amber-700" title="A batch on this bill has no cost price, so its margin cannot be worked out">
                            Cost missing
                          </span>
                        ) : (
                          <div className={s.margin_amount < 0 ? 'text-red-600' : 'text-green-700'}>
                            ₹{Number(s.margin_amount).toFixed(2)}
                            <div className="text-xs">{Number(s.margin_pct).toFixed(2)}%</div>
                          </div>
                        )}
                      </td>
                    )}
                    <td className="py-2 pr-4">
                      <Badge variant="outline" className={`text-xs ${s.status==='voided' ? 'text-red-600' : 'text-green-700'}`}>
                        {s.status}
                      </Badge>
                    </td>
                    <td className="py-2 text-right space-x-1">
                      {s.status === 'completed' && s.billing_mode !== 'inpatient_bill' && Number(s.balance_due) > 0 && hasPerm('create_sale') && (
                        <Button size="sm" variant="ghost" className="text-green-700 text-xs" title="Collect payment"
                          onClick={() => setCollectSale(s)}>
                          Collect
                        </Button>
                      )}
                      <Button size="sm" variant="ghost" title="Preview & print invoice"
                        onClick={() => setPreviewSaleId(s.id)}>
                        <Printer className="h-3 w-3" />
                      </Button>
                      {s.status === 'completed' && hasPerm('create_sale_return') && (
                        <Button size="sm" variant="ghost" title="Sales return"
                          onClick={() => navigate(`/dashboard/pharmacy/sale-returns/new?saleId=${s.id}`)}>
                          <RotateCcw className="h-3 w-3 text-amber-600" />
                        </Button>
                      )}
                      {s.status === 'completed' && hasPerm('edit_sale') && (
                        <Button size="sm" variant="ghost" title="Edit sale"
                          onClick={() => navigate(`/dashboard/pharmacy/sales-counter/${s.id}/edit`)}>
                          <Pencil className="h-3 w-3 text-blue-600" />
                        </Button>
                      )}
                      {s.status === 'completed' && (
                        <Button size="sm" variant="ghost" onClick={() => { setVoidTarget(s); setVoidReason(''); setVoidOpen(true); }}>
                          <Ban className="h-3 w-3 text-red-500" />
                        </Button>
                      )}
                    </td>
                  </tr>
                ))}
              </tbody>
            </table>
          )}
      </CardContent>

      <CollectPaymentDialog
        open={!!collectSale}
        onOpenChange={(o) => { if (!o) setCollectSale(null); }}
        infoUrl={collectSale ? `/api/pharmacy/sales/${collectSale.id}/payments` : null}
        postUrl={collectSale ? `/api/pharmacy/sales/${collectSale.id}/payments` : null}
        subtitle={collectSale ? `${collectSale.sale_number} · ${collectSale.patient_name || 'Walk-in'}` : ''}
        onSuccess={() => { toast({ title: 'Payment recorded' }); load(); }}
      />

      <Dialog open={voidOpen} onOpenChange={setVoidOpen}>
        <DialogContent className="max-w-md">
          <DialogHeader><DialogTitle>Void Sale {voidTarget?.sale_number}</DialogTitle></DialogHeader>
          <div>
            <Label>Reason</Label>
            <Textarea value={voidReason} onChange={e => setVoidReason(e.target.value)} placeholder="Customer cancelled, wrong meds, etc." />
            <p className="text-xs text-gray-500 mt-2">
              {voidTarget?.stock_affected === false
                ? 'This sale was imported without stock changes — voiding will not adjust inventory.'
                : 'Voiding will restore stock to each batch and reverse the sale.'}
            </p>
          </div>
          <DialogFooter>
            <Button variant="outline" onClick={() => setVoidOpen(false)}>Cancel</Button>
            <Button onClick={submitVoid} disabled={!voidReason} className="bg-red-600 hover:bg-red-700">Void</Button>
          </DialogFooter>
        </DialogContent>
      </Dialog>

      <PdfPreviewDialog
        open={!!previewSaleId}
        onClose={() => setPreviewSaleId(null)}
        title="Sale Invoice Preview"
        path={previewSaleId ? `/api/pharmacy/sales/${previewSaleId}/invoice/pdf` : null}
        filename="pharmacy-invoice.pdf"
        whatsapp={(() => {
          const sale = rows.find((r) => r.id === previewSaleId);
          return sale ? { kind: 'pharmacy_invoice', phone: sale.patient_phone, patientName: sale.patient_name } : null;
        })()}
      />

      <MappedImportDialog
        open={importOpen}
        onOpenChange={setImportOpen}
        onImported={load}
        title="Import previous sales"
        entityLabel="sales"
        inspectUrl="/api/pharmacy/sales/import/inspect"
        importUrl="/api/pharmacy/sales/import"
        templateUrl="/api/pharmacy/sales/import/template"
        mappingsUrl="/api/pharmacy/sales/import/mappings"
        mapFields={SALE_MAP_FIELDS}
        showDuplicateSelect={false}
        showAffectStock
        defaultAffectStock={false}
        showUnmatchedMedicines
        requireAny={[['medicine_code', 'medicine_name']]}
        detailsHelp="Upload a historical POS export or our template. Map columns, then preview. Missing catalog items can be added before import. Use Record only when migrating history so inventory is not changed."
        importHelp="Preview grouped sales, add any unmatched medicines, then confirm. Same sale number groups line items into one bill."
      />
    </Card>
  );
}
