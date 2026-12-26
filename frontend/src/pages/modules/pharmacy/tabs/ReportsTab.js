import React, { useEffect, useState } from 'react';
import axios from 'axios';
import { Card, CardContent, CardHeader, CardTitle } from '../../../../components/ui/card';
import { Button } from '../../../../components/ui/button';
import { Input } from '../../../../components/ui/input';
import { Label } from '../../../../components/ui/label';
import { Select, SelectContent, SelectItem, SelectTrigger, SelectValue } from '../../../../components/ui/select';
import { Link } from 'react-router-dom';
import { Download, Play, Printer } from 'lucide-react';
import { printPdfFromUrl } from '../../../../utils/printPdf';
import PharmacyStoreSelector from '../../../../components/pharmacy/PharmacyStoreSelector';
import { usePharmacyStore } from '../../../../contexts/PharmacyStoreContext';

import { pharmacyNoSpinInputClass } from '../../../../utils/pharmacyUnits';
import { localDateString } from '../../../../utils/localDate';

// Each report definition can opt into:
//   dateRange:    show From / To inputs
//   singleDate:   show a single Date input (POSTed as `date` param)
//   groupOptions: list of values for the `group_by` dropdown
//   daysParam:    show a numeric Days input (sent as `days`)
//   pdfPath:      the matching backend …/pdf endpoint (printable via Printer btn)
//   columns:      optional [{ key, label, fmt? }] — explicit table columns
//                 (otherwise every key in the rows is shown)
//   totals:       optional list of numeric column keys summed in a TOTAL row
//   totalCells:   optional { key: (sum) => value } for TOTAL cells that are not a
//                 plain sum, e.g. percentages; sum(key) adds up a column
//   filters:      optional [{ name, label, type: 'text'|'number'|'select'|'date'|'supplier'|'account_group', options?, default? }]
//                 extra query params (sent only when non-empty). `clientOnly: true`
//                 filters are not sent — they pick which list of a dict response to show.
//   rowsKey:      for dict responses — key of the row list, or fn(data, filterValues) → rows.
//                 A `summary` object on the response is shown above the table.
//   requires:     optional list of param names that must be set before Run
const fmtPayList = (v) => (Array.isArray(v) && v.length
  ? v.map(b => `${b.payment_type}: ${Number(b.grand_total || 0).toLocaleString()} (${b.sales_count})`).join(', ')
  : '—');
const fmtPct = (v) => (v === null || v === undefined ? '—' : `${Number(v).toFixed(2)}%`);
const fmtDateTime = (v) => (v ? String(v).replace('T', ' ').slice(0, 16) : '—');
const VOID_TYPE_LABELS = {
  sale_void: 'Sale void', sale_return_cancel: 'Sale return cancel',
  purchase_return_cancel: 'Purchase return cancel', purchase_revoke: 'Purchase revoke',
};

const isGroupLedgerView = (fv) => fv.view === 'by account group' && (!fv.supplier_id || fv.supplier_id === 'all');

const REPORTS = [
  { key: 'sales', label: 'Sales', path: '/api/pharmacy/reports/sales', dateRange: true,
    groupOptions: ['day', 'medicine', 'doctor', 'payment_type', 'patient', 'manufacturer', 'category', 'store'],
    columns: [
      { key: 'bucket', label: 'Group' },
      { key: 'sales_count', label: 'Sales' },
      { key: 'items_count', label: 'Items' },
      { key: 'subtotal', label: 'Subtotal' },
      { key: 'discount_total', label: 'Discount' },
      { key: 'tax_total', label: 'Tax' },
      { key: 'grand_total', label: 'Gross Sales' },
      { key: 'returns_count', label: 'Returns' },
      { key: 'returns_total', label: 'Returns Amt' },
      { key: 'net_total', label: 'Net Sales' },
      { key: 'net_revenue', label: 'Net excl. GST' },
      { key: 'net_cost', label: 'Cost' },
      { key: 'margin', label: 'Margin' },
      { key: 'margin_pct', label: 'Margin %', fmt: fmtPct },
      { key: 'cost_missing_items', label: 'Items without cost' },
    ],
    totals: ['subtotal', 'discount_total', 'tax_total', 'grand_total', 'returns_total', 'net_total',
      'net_revenue', 'net_cost', 'margin', 'cost_missing_items'],
    totalCells: { margin_pct: (sum) => (sum('net_revenue') > 0 ? (sum('margin') / sum('net_revenue')) * 100 : 0) },
    pdfPath: '/api/pharmacy/reports/sales/pdf' },
  { key: 'purchases', label: 'Purchases', path: '/api/pharmacy/reports/purchases', dateRange: true,
    groupOptions: ['day', 'supplier'],
    pdfPath: '/api/pharmacy/reports/purchases/pdf' },
  { key: 'stock', label: 'Stock on Hand', path: '/api/pharmacy/reports/stock-on-hand',
    pdfPath: '/api/pharmacy/reports/stock-on-hand/pdf' },
  { key: 'narcotic', label: 'Narcotic Register', path: '/api/pharmacy/reports/narcotic-register',
    dateRange: true,
    pdfPath: '/api/pharmacy/reports/narcotic-register/pdf' },
  { key: 'tax', label: 'Tax Summary', path: '/api/pharmacy/reports/tax-summary', dateRange: true,
    pdfPath: '/api/pharmacy/reports/tax-summary/pdf' },
  { key: 'daily_closeout', label: 'Daily Closeout', path: '/api/pharmacy/reports/daily-closeout',
    singleDate: true,
    columns: [
      { key: 'cashier_name', label: 'Cashier', fmt: v => v || '(unknown)' },
      { key: 'sales_count', label: 'Sales' },
      { key: 'voided_count', label: 'Voided' },
      { key: 'gross', label: 'Gross' },
      { key: 'discount', label: 'Discount' },
      { key: 'tax', label: 'Tax' },
      { key: 'net', label: 'Net Sales' },
      { key: 'by_payment', label: 'By Payment', fmt: fmtPayList },
      { key: 'returns_count', label: 'Returns' },
      { key: 'returns_total', label: 'Returns Amt' },
      { key: 'refunds_by_method', label: 'Refunds', fmt: fmtPayList },
      { key: 'net_after_returns', label: 'Net After Returns' },
      { key: 'cash_collected', label: 'Cash In' },
      { key: 'cash_refunded', label: 'Cash Refunded' },
      { key: 'net_cash', label: 'Net Cash' },
    ],
    totals: ['gross', 'discount', 'tax', 'net', 'returns_total', 'net_after_returns',
      'cash_collected', 'cash_refunded', 'net_cash'],
    pdfPath: '/api/pharmacy/reports/daily-closeout/pdf' },
  { key: 'margin', label: 'Profit / Margin', path: '/api/pharmacy/reports/margin',
    dateRange: true, groupOptions: ['day', 'medicine'],
    columns: [
      { key: 'bucket', label: 'Group' },
      { key: 'units_sold', label: 'Units Sold' },
      { key: 'returned_units', label: 'Units Returned' },
      { key: 'revenue', label: 'Gross Revenue (excl. GST)' },
      { key: 'returns_revenue', label: 'Returns' },
      { key: 'net_revenue', label: 'Net Revenue (excl. GST)' },
      { key: 'cost', label: 'Gross Cost' },
      { key: 'returns_cost', label: 'Returned Cost' },
      { key: 'net_cost', label: 'Net Cost' },
      { key: 'margin', label: 'Net Margin' },
      { key: 'margin_pct', label: 'Margin %', fmt: fmtPct },
      { key: 'cost_missing_items', label: 'Items without cost' },
    ],
    totals: ['revenue', 'returns_revenue', 'net_revenue', 'cost', 'returns_cost', 'net_cost', 'margin', 'cost_missing_items'],
    totalCells: { margin_pct: (sum) => (sum('net_revenue') > 0 ? (sum('margin') / sum('net_revenue')) * 100 : 0) },
    pdfPath: '/api/pharmacy/reports/margin/pdf' },
  { key: 'supplier_aging', label: 'Supplier Aging', path: '/api/pharmacy/reports/supplier-aging',
    pdfPath: '/api/pharmacy/reports/supplier-aging/pdf' },
  { key: 'movement', label: 'Movement (ABC)', path: '/api/pharmacy/reports/movement',
    daysParam: true,
    pdfPath: '/api/pharmacy/reports/movement/pdf' },
  { key: 'sale_returns', label: 'Sale Return Register', path: '/api/pharmacy/reports/sale-returns',
    dateRange: true,
    filters: [
      { name: 'patient', label: 'Patient / phone', type: 'text' },
      { name: 'status', label: 'Status', type: 'select', default: 'confirmed',
        options: ['confirmed', 'draft', 'cancelled', 'all'] },
    ],
    columns: [
      { key: 'return_number', label: 'Return #' },
      { key: 'return_date', label: 'Date' },
      { key: 'sale_number', label: 'Sale #' },
      { key: 'patient_name', label: 'Patient' },
      { key: 'store_name', label: 'Store' },
      { key: 'items_count', label: 'Items' },
      { key: 'taxable_value', label: 'Taxable' },
      { key: 'tax_total', label: 'Tax' },
      { key: 'grand_total', label: 'Total' },
      { key: 'settlement_method', label: 'Refund Via' },
      { key: 'settlement_amount', label: 'Refunded' },
      { key: 'confirmed_by_name', label: 'Confirmed By' },
      { key: 'status', label: 'Status' },
      { key: 'reason', label: 'Reason' },
    ],
    totals: ['taxable_value', 'tax_total', 'grand_total', 'settlement_amount'],
    pdfPath: '/api/pharmacy/reports/sale-returns/pdf' },
  { key: 'purchase_returns', label: 'Purchase Return Register', path: '/api/pharmacy/reports/purchase-returns',
    dateRange: true,
    filters: [
      { name: 'supplier', label: 'Supplier', type: 'text' },
      { name: 'status', label: 'Status', type: 'select', default: 'active',
        options: ['active', 'all', 'confirmed', 'challan_created', 'cn_recorded', 'debit_note_issued', 'completed', 'draft', 'cancelled'] },
    ],
    columns: [
      { key: 'return_number', label: 'Return #' },
      { key: 'return_date', label: 'Date' },
      { key: 'supplier_name', label: 'Supplier' },
      { key: 'supplier_gstin', label: 'GSTIN' },
      { key: 'purchase_number', label: 'Purchase #' },
      { key: 'supplier_invoice', label: 'Supplier Inv.' },
      { key: 'store_name', label: 'Store' },
      { key: 'taxable_value', label: 'Taxable' },
      { key: 'total_tax', label: 'Tax' },
      { key: 'grand_total', label: 'Total' },
      { key: 'credit_note_total', label: 'Supplier CN' },
      { key: 'debit_note_total', label: 'Debit Note' },
      { key: 'status', label: 'Status' },
    ],
    totals: ['taxable_value', 'total_tax', 'grand_total', 'credit_note_total', 'debit_note_total'],
    pdfPath: '/api/pharmacy/reports/purchase-returns/pdf' },
  { key: 'discount_register', label: 'Discount Register', path: '/api/pharmacy/reports/discount-register',
    dateRange: true, groupOptions: ['invoice', 'cashier'],
    filters: [{ name: 'min_discount_pct', label: 'Min disc %', type: 'number' }],
    columns: [
      { key: 'bucket', label: 'Invoice / Cashier' },
      { key: 'sale_date', label: 'Date', fmt: fmtDateTime },
      { key: 'cashier_name', label: 'Cashier' },
      { key: 'patient_name', label: 'Patient' },
      { key: 'invoices_count', label: 'Invoices' },
      { key: 'gross_amount', label: 'Gross' },
      { key: 'line_discount', label: 'Line Disc.' },
      { key: 'bill_discount', label: 'Bill Disc.' },
      { key: 'discount_total', label: 'Total Disc.' },
      { key: 'discount_pct', label: 'Disc %', fmt: fmtPct },
      { key: 'max_discount_pct', label: 'Max %', fmt: fmtPct },
      { key: 'grand_total', label: 'Billed' },
    ],
    totals: ['invoices_count', 'gross_amount', 'line_discount', 'bill_discount', 'discount_total', 'grand_total'],
    pdfPath: '/api/pharmacy/reports/discount-register/pdf' },
  { key: 'void_register', label: 'Void / Cancellation Register', path: '/api/pharmacy/reports/void-register',
    dateRange: true,
    filters: [{ name: 'doc_type', label: 'Type', type: 'select', default: 'all',
      options: ['all', 'sale_void', 'sale_return_cancel', 'purchase_return_cancel', 'purchase_revoke'] }],
    columns: [
      { key: 'doc_type', label: 'Type', fmt: v => VOID_TYPE_LABELS[v] || v || '—' },
      { key: 'doc_number', label: 'Doc #' },
      { key: 'doc_date', label: 'Doc Date' },
      { key: 'event_at', label: 'Voided At', fmt: fmtDateTime },
      { key: 'created_by_name', label: 'Created By' },
      { key: 'actioned_by_name', label: 'Voided By' },
      { key: 'party', label: 'Patient / Supplier' },
      { key: 'store_name', label: 'Store' },
      { key: 'amount', label: 'Amount' },
      { key: 'reason', label: 'Reason' },
    ],
    totals: ['amount'],
    pdfPath: '/api/pharmacy/reports/void-register/pdf' },
  // ---- Inventory / procurement analytics (pharmacy_inventory_reports.py) ----
  { key: 'expiry', label: 'Expiry Report', path: '/api/pharmacy/reports/expiry',
    daysParam: true, dateRange: true,
    filters: [
      { name: 'view', label: 'View', type: 'select', clientOnly: true, default: 'expired',
        options: ['expired', 'expiring', 'return_to_supplier', 'monthly_loss'] },
      { name: 'return_window_days', label: 'Return window (d)', type: 'number' },
    ],
    rowsKey: (d, fv) => d[fv.view || 'expired'] || [],
    columns: (fv) => ((fv.view || 'expired') === 'monthly_loss' ? [
      { key: 'month', label: 'Month' },
      { key: 'batches_written_off', label: 'Batches' },
      { key: 'medicines', label: 'Medicines' },
      { key: 'qty_written_off', label: 'Qty' },
      { key: 'loss_value_cost', label: 'Loss @ Cost' },
    ] : [
      { key: 'medicine_name', label: 'Medicine' },
      { key: 'batch_number', label: 'Batch' },
      { key: 'expiry_date', label: 'Expiry' },
      { key: 'days_to_expiry', label: 'Days' },
      { key: 'qty', label: 'Qty' },
      { key: 'cost_value', label: 'Value @ Cost' },
      { key: 'mrp_value', label: 'Value @ MRP' },
      { key: 'supplier_name', label: 'Supplier' },
      { key: 'supplier_phone', label: 'Phone' },
      { key: 'purchase_number', label: 'Purchase #' },
      { key: 'store', label: 'Store' },
    ]),
    totals: ['qty', 'cost_value', 'mrp_value', 'qty_written_off', 'loss_value_cost'],
    pdfPath: '/api/pharmacy/reports/expiry/pdf' },
  { key: 'dead_stock', label: 'Dead / Non-moving Stock', path: '/api/pharmacy/reports/dead-stock',
    daysParam: true, rowsKey: 'rows',
    filters: [{ name: 'exclude_recent_purchases', label: 'Hide new items', type: 'select', default: 'false',
      options: ['false', 'true'] }],
    columns: [
      { key: 'medicine_code', label: 'Code' },
      { key: 'medicine_name', label: 'Medicine' },
      { key: 'stock_qty', label: 'Qty' },
      { key: 'batches', label: 'Batches' },
      { key: 'value_cost', label: 'Value @ Cost' },
      { key: 'last_sale_date', label: 'Last Sale', fmt: v => v || 'Never' },
      { key: 'days_since_last_sale', label: 'Days Idle' },
      { key: 'last_purchase_date', label: 'Last Purchase' },
      { key: 'nearest_expiry', label: 'Nearest Expiry' },
    ],
    totals: ['stock_qty', 'value_cost'],
    pdfPath: '/api/pharmacy/reports/dead-stock/pdf' },
  { key: 'stock_statement', label: 'Stock Statement', path: '/api/pharmacy/reports/stock-statement',
    dateRange: true, rowsKey: 'rows', requires: ['date_from'],
    filters: [{ name: 'medicine_q', label: 'Medicine', type: 'text' }],
    columns: [
      { key: 'medicine_name', label: 'Medicine' },
      { key: 'opening_qty', label: 'Opening Qty' },
      { key: 'opening_value', label: 'Opening Value' },
      { key: 'purchase_in', label: 'Purchased' },
      { key: 'sale_out', label: 'Sold' },
      { key: 'sale_return_in', label: 'Sale Ret.' },
      { key: 'purchase_return_out', label: 'Purch. Ret.' },
      { key: 'transfer_in', label: 'Transfer In' },
      { key: 'transfer_out', label: 'Transfer Out' },
      { key: 'adjustment', label: 'Adjust.' },
      { key: 'expiry_writeoff', label: 'Expired' },
      { key: 'closing_qty', label: 'Closing Qty' },
      { key: 'closing_value', label: 'Closing Value' },
    ],
    totals: ['opening_value', 'closing_value'],
    pdfPath: '/api/pharmacy/reports/stock-statement/pdf' },
  { key: 'stock_valuation', label: 'Stock Valuation (as of date)', path: '/api/pharmacy/reports/stock-valuation',
    rowsKey: 'rows',
    filters: [
      { name: 'as_of', label: 'As of', type: 'date' },
      { name: 'medicine_q', label: 'Medicine', type: 'text' },
    ],
    columns: [
      { key: 'medicine_code', label: 'Code' },
      { key: 'medicine_name', label: 'Medicine' },
      { key: 'batches', label: 'Batches' },
      { key: 'qty', label: 'Qty' },
      { key: 'value_cost', label: 'Value @ Cost' },
      { key: 'value_mrp', label: 'Value @ MRP' },
    ],
    totals: ['qty', 'value_cost', 'value_mrp'],
    pdfPath: '/api/pharmacy/reports/stock-valuation/pdf' },
  { key: 'reorder', label: 'Reorder Suggestions', path: '/api/pharmacy/reports/reorder-suggestions',
    rowsKey: 'rows',
    filters: [
      { name: 'window_days', label: 'Sales window (d)', type: 'number', default: '30' },
      { name: 'lead_time_days', label: 'Lead time (d)', type: 'number', default: '7' },
      { name: 'cover_days', label: 'Cover (d)', type: 'number', default: '30' },
      { name: 'safety_days', label: 'Safety (d)', type: 'number', default: '0' },
      { name: 'only_needed', label: 'Only to order', type: 'select', default: 'true', options: ['true', 'false'] },
    ],
    columns: [
      { key: 'medicine_name', label: 'Medicine' },
      { key: 'avg_daily_sales', label: 'Avg/Day' },
      { key: 'stock_on_hand', label: 'Stock' },
      { key: 'days_of_cover', label: 'Days Cover' },
      { key: 'min_qty', label: 'Reorder Level' },
      { key: 'reorder_point', label: 'Reorder Point' },
      { key: 'suggested_qty', label: 'Order Qty' },
      { key: 'suggested_strips', label: 'Packs' },
      { key: 'last_supplier', label: 'Last Supplier' },
      { key: 'preferred_supplier', label: 'Preferred Supplier' },
      { key: 'last_purchase_date', label: 'Last Purchase' },
      { key: 'last_purchase_rate', label: 'Last Rate' },
      { key: 'last_mrp', label: 'Last MRP' },
      { key: 'est_order_value', label: 'Est. Value' },
    ],
    totals: ['est_order_value'],
    pdfPath: '/api/pharmacy/reports/reorder-suggestions/pdf' },
  { key: 'adj_transfer', label: 'Adjustment & Transfer Register', path: '/api/pharmacy/reports/adjustment-transfer-register',
    dateRange: true,
    filters: [
      { name: 'view', label: 'View', type: 'select', clientOnly: true, default: 'adjustments',
        options: ['adjustments', 'transfers', 'transfers_by_status'] },
      { name: 'transfer_status', label: 'Transfer status', type: 'select', default: 'any',
        options: ['any', 'draft', 'confirmed', 'revoked', 'revoked_partial'] },
    ],
    rowsKey: (d, fv) => d[fv.view || 'adjustments'] || [],
    columns: (fv) => {
      const view = fv.view || 'adjustments';
      if (view === 'transfers_by_status') {
        return [{ key: 'status', label: 'Status' }, { key: 'transfers', label: 'Transfers' },
          { key: 'qty', label: 'Qty' }, { key: 'value', label: 'Value' }];
      }
      if (view === 'transfers') {
        return [
          { key: 'date', label: 'Date' }, { key: 'transfer_number', label: 'Transfer #' },
          { key: 'status', label: 'Status' }, { key: 'from_store', label: 'From' },
          { key: 'to_store', label: 'To' }, { key: 'direction', label: 'Dir.' },
          { key: 'medicine_name', label: 'Medicine' }, { key: 'batch_number', label: 'Batch' },
          { key: 'qty', label: 'Qty' }, { key: 'value', label: 'Value' },
        ];
      }
      return [
        { key: 'date', label: 'Date', fmt: fmtDateTime }, { key: 'type', label: 'Type' },
        { key: 'medicine_name', label: 'Medicine' }, { key: 'batch_number', label: 'Batch' },
        { key: 'store', label: 'Store' }, { key: 'qty_change', label: 'Qty' },
        { key: 'value_change', label: 'Value' }, { key: 'reason', label: 'Reason' },
        { key: 'performed_by', label: 'By' },
      ];
    },
    totals: ['qty', 'value', 'value_change'],
    pdfPath: '/api/pharmacy/reports/adjustment-transfer-register/pdf' },
  { key: 'supplier_ledger', label: 'Supplier Ledger', path: '/api/pharmacy/reports/supplier-ledger',
    dateRange: true, noStore: true,
    // With one supplier chosen the report is that supplier's statement, so the view does not apply.
    rowsKey: (d, fv) => (isGroupLedgerView(fv) ? d.groups : d.rows) || [],
    filters: [
      { name: 'supplier_id', label: 'Supplier', type: 'supplier', default: 'all' },
      { name: 'account_group', label: 'Account Group', type: 'account_group', default: 'all' },
      { name: 'view', label: 'View', type: 'select', clientOnly: true, default: 'by supplier',
        options: ['by supplier', 'by account group'] },
    ],
    columns: (fv) => ((fv.supplier_id && fv.supplier_id !== 'all') ? [
      { key: 'date', label: 'Date' }, { key: 'reference', label: 'Ref' },
      { key: 'description', label: 'Particulars' },
      { key: 'debit', label: 'Debit (paid)' }, { key: 'credit', label: 'Credit (billed)' },
      { key: 'balance', label: 'Balance' },
    ] : [
      ...(isGroupLedgerView(fv)
        ? [{ key: 'account_group', label: 'Account Group' }, { key: 'suppliers', label: 'Suppliers' }]
        : [{ key: 'supplier_name', label: 'Supplier' }, { key: 'account_group', label: 'Account Group' }]),
      { key: 'opening_balance', label: 'Opening' },
      { key: 'purchases', label: 'Purchases' }, { key: 'payments', label: 'Payments' },
      { key: 'debit_notes', label: 'Debit Notes' }, { key: 'closing_balance', label: 'Closing' },
    ]),
    totals: ['opening_balance', 'purchases', 'payments', 'debit_notes', 'closing_balance', 'debit', 'credit'],
    pdfPath: '/api/pharmacy/reports/supplier-ledger/pdf' },
  { key: 'price_history', label: 'Purchase Price History', path: '/api/pharmacy/reports/purchase-price-history',
    dateRange: true, rowsKey: 'rows',
    filters: [
      { name: 'medicine_q', label: 'Medicine', type: 'text' },
      { name: 'supplier_id', label: 'Supplier', type: 'supplier', default: 'all' },
      { name: 'threshold_pct', label: 'Flag above %', type: 'number', default: '10' },
      { name: 'only_changes', label: 'Only changes', type: 'select', default: 'false', options: ['false', 'true'] },
      { name: 'only_flagged', label: 'Only flagged', type: 'select', default: 'false', options: ['false', 'true'] },
    ],
    columns: [
      { key: 'medicine_name', label: 'Medicine' }, { key: 'date', label: 'Date' },
      { key: 'supplier_name', label: 'Supplier' }, { key: 'purchase_number', label: 'Purchase #' },
      { key: 'batch_number', label: 'Batch' }, { key: 'pack_size', label: 'Pack' },
      { key: 'purchase_rate', label: 'Rate' }, { key: 'prev_rate', label: 'Prev Rate' },
      { key: 'rate_change_pct', label: 'Rate Δ%', fmt: fmtPct },
      { key: 'mrp', label: 'MRP' }, { key: 'mrp_change_pct', label: 'MRP Δ%', fmt: fmtPct },
      { key: 'prev_supplier', label: 'Prev Supplier' },
      { key: 'flagged', label: 'Flag', fmt: v => (v ? '▲ above limit' : '') },
    ],
    pdfPath: '/api/pharmacy/reports/purchase-price-history/pdf' },
  { key: 'rx_conversion', label: 'Rx → Pharmacy Conversion', path: '/api/pharmacy/reports/rx-conversion',
    dateRange: true, noStore: true,
    filters: [
      { name: 'view', label: 'View', type: 'select', clientOnly: true, default: 'by_doctor',
        options: ['by_doctor', 'lost_medicines'] },
      { name: 'source', label: 'Source', type: 'select', default: 'all', options: ['all', 'op', 'ip'] },
    ],
    rowsKey: (d, fv) => d[fv.view || 'by_doctor'] || [],
    columns: (fv) => ((fv.view || 'by_doctor') === 'lost_medicines' ? [
      { key: 'medicine_name', label: 'Medicine' }, { key: 'rx_count', label: 'Rx' },
      { key: 'qty_prescribed', label: 'Prescribed' }, { key: 'qty_dispensed', label: 'Dispensed' },
      { key: 'qty_lost', label: 'Lost Qty' }, { key: 'value_lost', label: 'Lost Value' },
    ] : [
      { key: 'doctor_name', label: 'Doctor' }, { key: 'rx_written', label: 'Rx Written' },
      { key: 'rx_cancelled', label: 'Cancelled' }, { key: 'rx_fully_dispensed', label: 'Fully Disp.' },
      { key: 'rx_partially_dispensed', label: 'Partial' }, { key: 'rx_not_dispensed', label: 'Not Disp.' },
      { key: 'rx_conversion_pct', label: 'Rx Conv %', fmt: fmtPct },
      { key: 'qty_prescribed', label: 'Qty Prescribed' }, { key: 'qty_dispensed', label: 'Qty Dispensed' },
      { key: 'qty_conversion_pct', label: 'Qty Conv %', fmt: fmtPct },
      { key: 'value_prescribed', label: 'Rx Value' }, { key: 'value_lost', label: 'Lost Value' },
    ]),
    totals: ['rx_written', 'rx_cancelled', 'qty_prescribed', 'qty_dispensed', 'qty_lost', 'value_prescribed', 'value_lost'],
    pdfPath: '/api/pharmacy/reports/rx-conversion/pdf' },
];

// Pull the row list out of a report response (plain list, or dict + rowsKey).
const extractRows = (def, data, fv) => {
  if (Array.isArray(data)) return data;
  if (!data || !def.rowsKey) return [];
  const out = typeof def.rowsKey === 'function' ? def.rowsKey(data, fv || {}) : data[def.rowsKey];
  return Array.isArray(out) ? out : [];
};

const errText = (err) => {
  const d = err?.response?.data?.detail;
  if (typeof d === 'string') return d;
  if (Array.isArray(d)) return d.map(x => x?.msg || JSON.stringify(x)).join('; ');
  return 'Failed to run report';
};

const TODAY = () => localDateString();

export default function ReportsTab() {
  const { storeParams, multiStoreEnabled } = usePharmacyStore();
  const [report, setReport] = useState('sales');
  const [dateFrom, setDateFrom] = useState('');
  const [dateTo, setDateTo] = useState('');
  const [singleDate, setSingleDate] = useState(TODAY());
  const [days, setDays] = useState(90);
  const [groupBy, setGroupBy] = useState('day');
  const [rows, setRows] = useState([]);
  const [loading, setLoading] = useState(false);
  const [filterValues, setFilterValues] = useState({});
  const [rawData, setRawData] = useState(null);
  const [runError, setRunError] = useState('');
  const [suppliers, setSuppliers] = useState([]);
  const [accountGroups, setAccountGroups] = useState([]);

  const def = REPORTS.find(r => r.key === report);
  const needsSuppliers = (def.filters || []).some(f => f.type === 'supplier');
  // Effective filter values (explicit or default) — drives clientOnly views + column sets.
  const effFilters = Object.fromEntries((def.filters || []).map(f => [f.name, filterValues[f.name] ?? f.default]));
  const summary = rawData && !Array.isArray(rawData) && rawData.summary ? rawData.summary : null;

  useEffect(() => {
    if (!needsSuppliers || suppliers.length) return;
    axios.get('/api/pharmacy/suppliers', { params: { active_only: false } })
      .then(r => setSuppliers(Array.isArray(r.data) ? r.data : []))
      .catch(() => setSuppliers([]));
  }, [needsSuppliers, suppliers.length]);

  const needsAccountGroups = (def.filters || []).some(f => f.type === 'account_group');
  useEffect(() => {
    if (!needsAccountGroups) return;
    axios.get('/api/pharmacy/suppliers/account-groups')
      .then(r => setAccountGroups(Array.isArray(r.data) ? r.data : []))
      .catch(() => setAccountGroups([]));
  }, [needsAccountGroups]);

  const buildParams = () => {
    const params = def.noStore ? {} : { ...storeParams };
    if (def.dateRange) {
      if (dateFrom) params.date_from = dateFrom;
      if (dateTo) params.date_to = dateTo;
    }
    if (def.singleDate && singleDate) params.date = singleDate;
    if (def.daysParam) params.days = days;
    if (def.groupOptions) params.group_by = groupBy;
    (def.filters || []).forEach(f => {
      if (f.clientOnly) return;
      const v = filterValues[f.name] ?? f.default;
      if ((f.type === 'supplier' || f.type === 'account_group' || f.name === 'transfer_status') && (v === 'all' || v === 'any')) return;
      if (v !== undefined && v !== null && String(v).trim() !== '') params[f.name] = v;
    });
    return params;
  };

  const run = async () => {
    const params = buildParams();
    const missing = (def.requires || []).filter(k => !params[k]);
    if (missing.length) {
      setRunError(`Please set: ${missing.join(', ').replace(/_/g, ' ')}`);
      return;
    }
    setLoading(true);
    setRunError('');
    try {
      const r = await axios.get(def.path, { params });
      setRawData(r.data);
      setRows(extractRows(def, r.data, effFilters));
    } catch (err) {
      setRawData(null); setRows([]); setRunError(errText(err));
    }
    finally { setLoading(false); }
  };

  // Union keys across all rows so sparse columns aren't dropped from CSV.
  const csvKeys = () => {
    const set = new Set();
    rows.forEach(r => Object.keys(r || {}).forEach(k => set.add(k)));
    return Array.from(set);
  };

  const exportCsv = () => {
    if (!rows.length) return;
    const keys = csvKeys();
    const csv = [
      keys.join(','),
      ...rows.map(r => keys.map(k => JSON.stringify(r[k] ?? '')).join(','))
    ].join('\n');
    const blob = new Blob([csv], { type: 'text/csv' });
    const url = URL.createObjectURL(blob);
    const a = document.createElement('a');
    a.href = url; a.download = `pharmacy_${report}.csv`; a.click();
    URL.revokeObjectURL(url);
  };

  const printPdf = () => {
    if (!def.pdfPath) return;
    printPdfFromUrl(def.pdfPath, { params: buildParams() });
  };

  return (
    <Card>
      <CardHeader>
        <CardTitle>Reports</CardTitle>
        <p className="text-sm text-gray-600 font-normal mt-1">
          Stock, narcotic, margin, and closeout stay here. Hospital-wide sales, GST HSN registers, and CA Excel exports are under{' '}
          <Link to="/dashboard/billing/reports" className="text-blue-600 hover:underline">Billing → Reports</Link>
          {', '}
          <Link to="/dashboard/billing/gst" className="text-blue-600 hover:underline">GST Reports</Link>
          {' '}and{' '}
          <Link to="/dashboard/billing/sales-summary" className="text-blue-600 hover:underline">Sales Summary</Link>.
        </p>
      </CardHeader>
      <CardContent>
        <div className="flex flex-wrap gap-3 items-end mb-4">
          <div>
            <Label className="text-xs">Report</Label>
            <Select value={report} onValueChange={v => {
              setReport(v); setRows([]); setFilterValues({}); setRawData(null); setRunError('');
              const next = REPORTS.find(r => r.key === v);
              if (next?.groupOptions && !next.groupOptions.includes(groupBy)) {
                setGroupBy(next.groupOptions[0]);
              }
            }}>
              <SelectTrigger className="w-44"><SelectValue /></SelectTrigger>
              <SelectContent>
                {REPORTS.map(r => <SelectItem key={r.key} value={r.key}>{r.label}</SelectItem>)}
              </SelectContent>
            </Select>
          </div>
          {def.dateRange && <>
            <div><Label className="text-xs">From</Label><Input type="date" value={dateFrom} onChange={e => setDateFrom(e.target.value)} className="w-36" /></div>
            <div><Label className="text-xs">To</Label><Input type="date" value={dateTo} onChange={e => setDateTo(e.target.value)} className="w-36" /></div>
          </>}
          {def.singleDate && (
            <div><Label className="text-xs">Date</Label><Input type="date" value={singleDate} onChange={e => setSingleDate(e.target.value)} className="w-36" /></div>
          )}
          {def.daysParam && (
            <div><Label className="text-xs">Days</Label><Input type="number" value={days} onChange={e => setDays(parseInt(e.target.value) || 30)} className={`w-24 ${pharmacyNoSpinInputClass}`} /></div>
          )}
          {def.groupOptions && (
            <div>
              <Label className="text-xs">Group by</Label>
              <Select value={groupBy} onValueChange={setGroupBy}>
                <SelectTrigger className="w-36"><SelectValue /></SelectTrigger>
                <SelectContent>
                  {def.groupOptions.map(g => <SelectItem key={g} value={g}>{g}</SelectItem>)}
                </SelectContent>
              </Select>
            </div>
          )}
          {(def.filters || []).map(f => {
            const val = filterValues[f.name] ?? f.default ?? '';
            const setVal = v => {
              setFilterValues(prev => ({ ...prev, [f.name]: v }));
              if (f.clientOnly && rawData) setRows(extractRows(def, rawData, { ...effFilters, [f.name]: v }));
            };
            return (
              <div key={f.name}>
                <Label className="text-xs">{f.label}</Label>
                {f.type === 'supplier' ? (
                  <Select value={String(val || 'all')} onValueChange={setVal}>
                    <SelectTrigger className="w-48"><SelectValue /></SelectTrigger>
                    <SelectContent>
                      <SelectItem value="all">All suppliers</SelectItem>
                      {suppliers.map(s => <SelectItem key={s.id} value={String(s.id)}>{s.name}</SelectItem>)}
                    </SelectContent>
                  </Select>
                ) : f.type === 'account_group' ? (
                  <Select value={String(val || 'all')} onValueChange={setVal}>
                    <SelectTrigger className="w-48"><SelectValue /></SelectTrigger>
                    <SelectContent>
                      <SelectItem value="all">All account groups</SelectItem>
                      {accountGroups.map(g => <SelectItem key={g.name} value={g.name}>{g.name}</SelectItem>)}
                    </SelectContent>
                  </Select>
                ) : f.type === 'date' ? (
                  <Input type="date" value={val} onChange={e => setVal(e.target.value)} className="w-36" />
                ) : f.type === 'select' ? (
                  <Select value={val} onValueChange={setVal}>
                    <SelectTrigger className="w-44"><SelectValue /></SelectTrigger>
                    <SelectContent>
                      {f.options.map(o => <SelectItem key={o} value={o}>{o}</SelectItem>)}
                    </SelectContent>
                  </Select>
                ) : (
                  <Input type={f.type === 'number' ? 'number' : 'text'} value={val}
                    onChange={e => setVal(e.target.value)}
                    className={f.type === 'number' ? `w-24 ${pharmacyNoSpinInputClass}` : 'w-40'} />
                )}
              </div>
            );
          })}
          {multiStoreEnabled && !def.noStore && (
            <div>
              <Label className="text-xs">Store</Label>
              <PharmacyStoreSelector compact />
            </div>
          )}
          <Button onClick={run} disabled={loading}><Play className="h-3 w-3 mr-1" /> Run</Button>
          <Button variant="outline" onClick={exportCsv} disabled={!rows.length}><Download className="h-3 w-3 mr-1" /> CSV</Button>
          {def.pdfPath && (
            <Button variant="outline" onClick={printPdf}><Printer className="h-3 w-3 mr-1" /> Print</Button>
          )}
        </div>

        {runError && <p className="text-sm text-red-600 mb-3">{runError}</p>}
        {summary && !loading && (
          <div className="flex flex-wrap gap-x-4 gap-y-1 mb-3 text-xs text-gray-700 bg-gray-50 border rounded p-2">
            {Object.entries(summary)
              .filter(([, v]) => v === null || ['string', 'number', 'boolean'].includes(typeof v))
              .map(([k, v]) => (
                <span key={k}><span className="text-gray-500">{k.replace(/_/g, ' ')}:</span>{' '}
                  <b>{typeof v === 'number' ? Number(v).toLocaleString() : String(v ?? '—')}</b></span>
              ))}
          </div>
        )}
        {loading ? <p className="text-center py-6 text-sm text-gray-500">Running…</p>
          : rows.length === 0 ? <p className="text-center py-6 text-sm text-gray-500">No data. Run a report.</p>
          : (() => {
            const defCols = typeof def.columns === 'function' ? def.columns(effFilters) : def.columns;
            const cols = defCols || csvKeys().map(k => ({ key: k, label: k }));
            const totalKeys = new Set(def.totals || []);
            const sumColumn = (key) => rows.reduce((acc, r) => acc + (Number(r[key]) || 0), 0);
            const renderCell = (v) => {
              if (v === null || v === undefined) return '—';
              if (typeof v === 'number') return Number(v).toLocaleString();
              if (Array.isArray(v)) {
                return v.map(o => (
                  typeof o === 'object'
                    ? Object.entries(o).map(([k, vv]) => `${k}: ${vv}`).join(', ')
                    : String(o)
                )).join(' | ') || '—';
              }
              return String(v);
            };
            return (
              <div className="overflow-x-auto">
                <table className="w-full text-sm">
                  <thead>
                    <tr className="border-b text-left text-gray-600">
                      {cols.map(c => <th key={c.key} className="py-2 pr-4">{c.label}</th>)}
                    </tr>
                  </thead>
                  <tbody>
                    {rows.map((r, i) => (
                      <tr key={i} className="border-b hover:bg-gray-50">
                        {cols.map(c => (
                          <td key={c.key} className="py-2 pr-4 text-xs">{c.fmt ? c.fmt(r[c.key]) : renderCell(r[c.key])}</td>
                        ))}
                      </tr>
                    ))}
                  </tbody>
                  {totalKeys.size > 0 && (
                    <tfoot>
                      <tr className="border-t-2 font-semibold">
                        {cols.map((c, ci) => (
                          <td key={c.key} className="py-2 pr-4 text-xs">
                            {totalKeys.has(c.key)
                              ? Number(sumColumn(c.key).toFixed(2)).toLocaleString()
                              : def.totalCells?.[c.key]
                                ? c.fmt(def.totalCells[c.key](sumColumn))
                                : (ci === 0 ? 'TOTAL' : '')}
                          </td>
                        ))}
                      </tr>
                    </tfoot>
                  )}
                </table>
              </div>
            );
          })()}
      </CardContent>
    </Card>
  );
}
