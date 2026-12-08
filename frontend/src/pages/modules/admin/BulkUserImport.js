import React, { useState } from 'react';
import { Button } from '../../../components/ui/button';
import {
  Dialog,
  DialogContent,
  DialogHeader,
  DialogTitle,
  DialogFooter,
} from '../../../components/ui/dialog';
import { useToast } from '../../../hooks/use-toast';
import {
  Upload,
  Download,
  CheckCircle2,
  XCircle,
  Loader2,
  Users,
  Stethoscope,
  HeartPulse,
  User,
} from 'lucide-react';
import axios from 'axios';

const ROLE_META = {
  all: {
    label: 'All users',
    icon: Users,
    description:
      'Same columns as Export Excel on the Users page. Required: username, email, first_name, ' +
      'last_name, role. Optional: password (blank = a temporary password is generated and shown once), ' +
      'phone, additional_roles (semicolon-separated), status (Active or Inactive). Doctor rows also need ' +
      'specialization and license_number, and can include fees, inpatient_fee_charge_mode (per_day or ' +
      'per_visit), and default_consultation_duration. super_admin rows are rejected. ' +
      'must_change_password and created_at are kept so the file matches the export; every imported user ' +
      'still must change their password on first login.',
    endpoint: '/api/admin/users/bulk-import',
    sampleFile: 'users_sample.csv',
  },
  doctor: {
    label: 'Doctors',
    icon: Stethoscope,
    description:
      'Required: username, email, first_name, last_name, password, specialization, license_number. ' +
      'Optional: phone, qualification, consultation_fee_inr, inpatient_fee_inr, emergency_fee_inr, ' +
      'experience_years, default_consultation_duration.',
    endpoint: '/api/admin/users/bulk-import-doctors',
    sampleFile: 'doctors_sample.csv',
  },
  nurse: {
    label: 'Nurses',
    icon: HeartPulse,
    description:
      'Required: username, email, first_name, last_name, password. Optional: phone.',
    endpoint: '/api/admin/users/bulk-import-nurses',
    sampleFile: 'nurses_sample.csv',
  },
  staff: {
    label: 'Staff',
    icon: User,
    description:
      'Required: username, email, first_name, last_name, role, password. ' +
      'Optional: phone, additional_roles (semicolon-separated). ' +
      'Allowed roles: hospital_admin, lab_admin, lab_technician, pharmacy_admin, pharmacist, ' +
      'billing_admin, inpatient_admin, canteen_admin, canteen_sales, frontdesk, receptionist. ' +
      'Doctors and nurses use their own tabs.',
    endpoint: '/api/admin/users/bulk-import-staff',
    sampleFile: 'staff_sample.csv',
  },
};

const BulkUserImportDialog = ({ open, onOpenChange, onImported }) => {
  const { toast } = useToast();
  const [role, setRole] = useState('all');
  const [file, setFile] = useState(null);
  const [busy, setBusy] = useState(false);
  const [result, setResult] = useState(null);

  const meta = ROLE_META[role];

  const resetState = () => {
    setFile(null);
    setResult(null);
    const input = document.getElementById('bulk-import-file');
    if (input) input.value = '';
  };

  const handleDownloadSample = async () => {
    // Use axios so the JWT token (set globally on axios.defaults.headers) is
    // sent. A plain <a href> would get a 401 and show a blank page.
    try {
      const { data } = await axios.get(
        `/api/admin/users/bulk-import-sample/${role}`,
        { responseType: 'blob' },
      );
      const url = window.URL.createObjectURL(new Blob([data], { type: 'text/csv' }));
      const a = document.createElement('a');
      a.href = url;
      a.download = meta.sampleFile;
      document.body.appendChild(a);
      a.click();
      a.remove();
      window.URL.revokeObjectURL(url);
    } catch (err) {
      toast({
        title: 'Could not download sample',
        description: err.message,
        variant: 'destructive',
      });
    }
  };

  const handleUpload = async () => {
    if (!file) {
      toast({ title: 'Pick an Excel or CSV file first', variant: 'destructive' });
      return;
    }
    setBusy(true);
    setResult(null);
    try {
      const form = new FormData();
      form.append('file', file);
      const { data } = await axios.post(meta.endpoint, form, {
        headers: { 'Content-Type': 'multipart/form-data' },
      });
      setResult(data);
      if (data.ok) {
        toast({
          title: `${meta.label} imported`,
          description: `Created ${data.created} user(s). Each must change their password on first login.`,
        });
        setFile(null);
        const input = document.getElementById('bulk-import-file');
        if (input) input.value = '';
        if (onImported) onImported();
      } else {
        toast({
          title: 'Import rejected',
          description: `Fix ${data.errors.length} row error(s) and try again — no users were created.`,
          variant: 'destructive',
        });
      }
    } catch (err) {
      const detail =
        typeof err.response?.data?.detail === 'string'
          ? err.response.data.detail
          : err.message;
      toast({ title: 'Upload failed', description: detail, variant: 'destructive' });
    } finally {
      setBusy(false);
    }
  };

  const Icon = meta.icon;

  return (
    <Dialog
      open={open}
      onOpenChange={(o) => {
        if (!o) resetState();
        onOpenChange(o);
      }}
    >
      <DialogContent className="max-w-2xl max-h-[90vh] overflow-y-auto">
        <DialogHeader>
          <DialogTitle className="flex items-center">
            <Users className="h-5 w-5 mr-2" />
            Bulk import users
          </DialogTitle>
        </DialogHeader>

        <div className="space-y-4">
          {/* Role picker */}
          <div className="flex flex-wrap gap-2">
            {Object.entries(ROLE_META).map(([key, m]) => {
              const RoleIcon = m.icon;
              return (
                <Button
                  key={key}
                  variant={role === key ? 'default' : 'outline'}
                  size="sm"
                  onClick={() => {
                    setRole(key);
                    resetState();
                  }}
                >
                  <RoleIcon className="h-4 w-4 mr-2" />
                  {m.label}
                </Button>
              );
            })}
          </div>

          {/* Format hint */}
          <div className="rounded-md border border-blue-100 bg-blue-50 p-3 text-sm text-blue-900 flex items-start gap-2">
            <Icon className="h-4 w-4 mt-0.5 shrink-0" />
            <div>
              <div className="font-medium mb-1">{meta.label} Excel / CSV format</div>
              <div className="text-xs leading-relaxed">{meta.description}</div>
              <div className="text-xs mt-1 text-blue-800">
                Passwords are hashed before storage. Every imported user is forced to
                change their password on first login.
              </div>
            </div>
          </div>

          {/* Actions */}
          <div className="flex flex-wrap items-center gap-2">
            <Button variant="outline" size="sm" onClick={handleDownloadSample}>
              <Download className="h-4 w-4 mr-2" />
              Download sample CSV
            </Button>

            <label className="inline-flex items-center cursor-pointer">
              <input
                id="bulk-import-file"
                type="file"
                accept=".xlsx,.csv,text/csv,application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
                className="hidden"
                onChange={(e) => {
                  setFile(e.target.files?.[0] || null);
                  setResult(null);
                }}
              />
              <Button variant="outline" size="sm" asChild>
                <span>
                  <Upload className="h-4 w-4 mr-2" />
                  {file ? file.name : 'Choose Excel or CSV...'}
                </span>
              </Button>
            </label>
          </div>

          {/* Result */}
          {result && result.ok && (
            <div className="rounded-md border border-green-200 bg-green-50 p-3 text-sm text-green-900">
              <div className="flex items-center gap-2 font-medium">
                <CheckCircle2 className="h-4 w-4" />
                Created {result.created} {meta.label.toLowerCase()}.
              </div>
              {result.generated_passwords && Object.keys(result.generated_passwords).length > 0 && (
                <div className="mt-2 rounded border border-amber-300 bg-amber-50 p-2 text-amber-900">
                  <div className="text-xs font-medium mb-1">
                    Temporary passwords (shown once — copy them now; users must change them at first login):
                  </div>
                  <table className="text-xs font-mono">
                    <tbody>
                      {Object.entries(result.generated_passwords).map(([u, pw]) => (
                        <tr key={u}>
                          <td className="pr-4">{u}</td>
                          <td>{pw}</td>
                        </tr>
                      ))}
                    </tbody>
                  </table>
                </div>
              )}
              {result.usernames?.length > 0 && (
                <div className="mt-2 text-xs">
                  Usernames: {result.usernames.join(', ')}
                </div>
              )}
            </div>
          )}

          {result && !result.ok && (
            <div className="rounded-md border border-red-200 bg-red-50 p-3 text-sm text-red-900">
              <div className="flex items-center gap-2 font-medium mb-2">
                <XCircle className="h-4 w-4" />
                No users were created — fix these row errors and try again:
              </div>
              <div className="max-h-64 overflow-auto">
                <table className="w-full text-xs">
                  <thead>
                    <tr className="border-b border-red-200 text-left">
                      <th className="py-1 pr-2 w-16">Line</th>
                      <th className="py-1 pr-2 w-40">Field</th>
                      <th className="py-1">Problem</th>
                    </tr>
                  </thead>
                  <tbody>
                    {result.errors.map((e, i) => (
                      <tr key={i} className="border-b border-red-100 last:border-0">
                        <td className="py-1 pr-2 font-mono">{e.line ?? '—'}</td>
                        <td className="py-1 pr-2 font-mono">{e.field ?? '—'}</td>
                        <td className="py-1">{e.message}</td>
                      </tr>
                    ))}
                  </tbody>
                </table>
              </div>
            </div>
          )}
        </div>

        <DialogFooter>
          <Button variant="outline" onClick={() => onOpenChange(false)}>
            Close
          </Button>
          <Button onClick={handleUpload} disabled={!file || busy}>
            {busy ? (
              <>
                <Loader2 className="h-4 w-4 mr-2 animate-spin" />
                Uploading...
              </>
            ) : (
              <>Import {meta.label.toLowerCase()}</>
            )}
          </Button>
        </DialogFooter>
      </DialogContent>
    </Dialog>
  );
};

export default BulkUserImportDialog;
