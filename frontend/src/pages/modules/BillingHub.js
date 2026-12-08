import React from 'react';
import { Routes, Route } from 'react-router-dom';
import ReferralManagementPage from './reception/ReferralManagementPage';
import BillingModule from './BillingModule';
import SalesSummaryPage from './billing/SalesSummaryPage';
import PurchaseSummaryPage from './billing/PurchaseSummaryPage';
import GstReportsPage from './billing/GstReportsPage';
import GstAuditExportPage from './billing/GstAuditExportPage';
import ReportsPage from './billing/ReportsPage';
import BillingDashboardPage from './billing/BillingDashboardPage';
import InsuranceReceivablesPage from './billing/InsuranceReceivablesPage';

/**
 * Top-level Billing hub. Bills stay on the index route so existing
 * /dashboard/billing links keep working; reports live on nested paths.
 */
export default function BillingHub() {
  return (
    <Routes>
      <Route index element={<BillingModule />} />
      <Route path="dashboard" element={<BillingDashboardPage />} />
      <Route path="insurance" element={<InsuranceReceivablesPage />} />
      <Route path="reports" element={<ReportsPage />} />
      <Route path="sales-summary" element={<SalesSummaryPage />} />
      <Route path="purchase-summary" element={<PurchaseSummaryPage />} />
      <Route path="gst" element={<GstReportsPage />} />
      <Route path="gst-export" element={<GstAuditExportPage />} />
      <Route path="referrals" element={<ReferralManagementPage />} />
      <Route path="*" element={<BillingModule />} />
    </Routes>
  );
}
