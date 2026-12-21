import React, { useState, useEffect } from 'react';
import { Card, CardContent, CardHeader, CardTitle } from '../../components/ui/card';
import { Button } from '../../components/ui/button';
import { Input } from '../../components/ui/input';
import { Label } from '../../components/ui/label';
import { Dialog, DialogContent, DialogHeader, DialogTitle, DialogDescription } from '../../components/ui/dialog';
import { useToast } from '../../hooks/use-toast';
import axios from 'axios';
import { useAuth } from '../../contexts/AuthContext';
import { Badge } from '../../components/ui/badge';
import {
  FolderSync, FolderOpen, Plus, X, Play, CheckCircle2, AlertCircle, Loader2, RefreshCw,
  Database, HardDrive, MapPin, ShieldCheck, Image, FileText, Settings, Timer, RotateCcw, AlertTriangle, Cloud, Upload, Download, Cpu, ScrollText
} from 'lucide-react';

function formatBytes(bytes) {
  const n = Number(bytes) || 0;
  if (n < 1024) return `${n} B`;
  const units = ['KB', 'MB', 'GB', 'TB'];
  let value = n / 1024;
  let unit = 0;
  while (value >= 1024 && unit < units.length - 1) {
    value /= 1024;
    unit += 1;
  }
  const digits = value >= 10 ? 1 : 2;
  return `${value.toFixed(digits)} ${units[unit]}`;
}

const BackupManagement = () => {
  const { user } = useAuth();
  const roleNames = (user?.roles || []).map((role) => (typeof role === 'string' ? role : role?.name)).filter(Boolean);
  const isSuperAdmin = roleNames.includes('super_admin');
  const canSeeStorage = isSuperAdmin || roleNames.includes('hospital_admin');
  const [loading, setLoading] = useState(true);
  const [systemInfo, setSystemInfo] = useState(null);
  const [locations, setLocations] = useState([]);
  const [newPath, setNewPath] = useState('');
  const [backing, setBacking] = useState(false);
  const [browsing, setBrowsing] = useState(false);
  const [backupResult, setBackupResult] = useState(null);
  const [mirrorStatus, setMirrorStatus] = useState(null);
  const [showMigrateDialog, setShowMigrateDialog] = useState(false);
  const [migratePath, setMigratePath] = useState('');
  const [migrating, setMigrating] = useState(false);
  const [migrateBrowsing, setMigrateBrowsing] = useState(false);
  const [snapshotStatus, setSnapshotStatus] = useState(null);
  const [gdriveStatus, setGdriveStatus] = useState(null);
  const [gdriveBacking, setGdriveBacking] = useState(false);
  const [gdriveLive, setGdriveLive] = useState(null);
  const [gdriveChecking, setGdriveChecking] = useState(false);
  const [logErrors, setLogErrors] = useState([]);
  const [showLogErrors, setShowLogErrors] = useState(false);
  const [logErrorsLoaded, setLogErrorsLoaded] = useState(false);
  const [restorePoints, setRestorePoints] = useState([]);
  const [showRestoreDialog, setShowRestoreDialog] = useState(false);
  const [selectedRestore, setSelectedRestore] = useState(null);
  const [restoring, setRestoring] = useState(false);
  const [uploadFile, setUploadFile] = useState(null);
  const [showUploadDialog, setShowUploadDialog] = useState(false);
  const [uploadingRestore, setUploadingRestore] = useState(false);
  // Machine-mismatch recovery: set when a restore/upload is blocked because the
  // backup's license belongs to another machine. { context: 'restore'|'upload', message, license_machine_id, current_machine_id }
  const [rebindInfo, setRebindInfo] = useState(null);
  const [rebindBusy, setRebindBusy] = useState(false);
  const [storage, setStorage] = useState(null);
  const [storageLoading, setStorageLoading] = useState(false);
  const [storageError, setStorageError] = useState('');
  const { toast } = useToast();

  const fetchSnapshotStatus = async () => {
    try { const res = await axios.get('/api/backup/snapshot-status'); setSnapshotStatus(res.data); } catch {}
  };

  const fetchGdriveStatus = async () => {
    try { const res = await axios.get('/api/backup/gdrive-status'); setGdriveStatus(res.data); } catch {}
  };

  const fetchGdriveLive = async () => {
    setGdriveChecking(true);
    try { const res = await axios.get('/api/backup/gdrive-health'); setGdriveLive(res.data); }
    catch { setGdriveLive(null); }
    finally { setGdriveChecking(false); }
  };

  const fetchLogErrors = async ({ openPopup = false } = {}) => {
    try {
      const res = await axios.get('/api/backup/log-errors');
      const errors = [...(res.data.errors || [])];
      const current = res.data.current || {};
      Object.entries(current).forEach(([source, msg]) => {
        if (!msg) return;
        if (errors.some((e) => (e.message || '').includes(msg))) return;
        errors.unshift({ timestamp: null, source, message: msg, level: 'ERROR', file: 'current' });
      });
      setLogErrors(errors);
      if (openPopup && errors.length > 0) {
        const fingerprint = errors.map((e) => `${e.source}:${e.message}`).join('|').slice(0, 800);
        if (sessionStorage.getItem('backup-log-errors-dismissed') !== fingerprint) {
          setShowLogErrors(true);
        }
      }
    } catch {
      setLogErrors([]);
    } finally {
      setLogErrorsLoaded(true);
    }
  };

  const dismissLogErrors = () => {
    const fingerprint = logErrors.map((e) => `${e.source}:${e.message}`).join('|').slice(0, 800);
    sessionStorage.setItem('backup-log-errors-dismissed', fingerprint);
    setShowLogErrors(false);
  };

  const fetchRestorePoints = async () => {
    try { const res = await axios.get('/api/backup/restore/list'); setRestorePoints(res.data.restore_points || []); } catch {}
  };

  const fetchAll = async () => {
    try {
      const [sysRes, locRes, mirrorRes] = await Promise.all([
        axios.get('/api/backup/system-info'),
        axios.get('/api/backup/locations'),
        axios.get('/api/backup/mirror-status'),
      ]);
      setSystemInfo(sysRes.data);
      setLocations(locRes.data.locations || []);
      setMirrorStatus(mirrorRes.data);
    } catch {} finally {
      setLoading(false);
    }
  };

  const fetchMirrorStatus = async () => {
    try {
      const res = await axios.get('/api/backup/mirror-status');
      setMirrorStatus(res.data);
    } catch {}
  };

  useEffect(() => {
    fetchAll();
    fetchSnapshotStatus();
    fetchRestorePoints();
    fetchGdriveStatus();
    fetchGdriveLive();
    fetchLogErrors({ openPopup: true });
    if (canSeeStorage) fetchStorage();
    const interval = setInterval(() => {
      if (document.hidden) return;
      fetchMirrorStatus(); fetchSnapshotStatus(); fetchGdriveStatus();
    }, 15000);
    return () => clearInterval(interval);
  }, [canSeeStorage]);

  const browseFolder = async (callback) => {
    setBrowsing(true);
    try {
      const res = await fetch('/api/backup/browse-folder');
      const data = await res.json();
      if (data.path) callback(data.path);
    } catch {} finally { setBrowsing(false); }
  };

  const saveLocations = async (newLocations) => {
    try {
      const res = await axios.put('/api/backup/locations', { locations: newLocations });
      setLocations(res.data.locations || []);
      if (res.data.errors?.length > 0) {
        toast({ variant: 'destructive', title: 'Some paths invalid', description: res.data.errors.map(e => `${e.path}: ${e.error}`).join('; ') });
      } else {
        toast({ title: 'Saved', description: 'Backup locations updated' });
      }
    } catch { toast({ variant: 'destructive', title: 'Error', description: 'Failed to save locations' }); }
  };

  const addLocation = () => {
    const path = newPath.trim();
    if (path && !locations.includes(path)) {
      saveLocations([...locations, path]);
      setNewPath('');
    }
  };

  const runBackup = async () => {
    setBacking(true); setBackupResult(null);
    try {
      const res = await axios.post('/api/backup/run');
      setBackupResult(res.data);
      const allOk = res.data.results?.every(r => r.success);
      toast({ title: allOk ? 'Backup Complete' : 'Backup Partial', description: allOk ? `Backed up to ${res.data.results.length} location(s)` : 'Some locations failed', variant: allOk ? 'default' : 'destructive' });
    } catch (error) {
      toast({ variant: 'destructive', title: 'Backup Failed', description: error.response?.data?.detail || 'Backup failed' });
    } finally { setBacking(false); }
  };

  const fetchStorage = async () => {
    setStorageLoading(true);
    try {
      const res = await axios.get('/api/backup/storage', { timeout: 120000 });
      setStorage(res.data);
      setStorageError('');
    } catch (error) {
      const detail = error.response?.data?.detail;
      setStorageError(typeof detail === 'string' ? detail : 'Could not read the data folder');
    } finally {
      setStorageLoading(false);
    }
  };

  const handleMigrate = async () => {
    if (!migratePath.trim()) return;
    setMigrating(true);
    try {
      const res = await axios.post('/api/backup/db-migrate', { new_folder: migratePath.trim() }, { timeout: 600000 });
      const leftovers = res.data.leftovers || [];
      toast({
        title: 'Data folder moved',
        description: leftovers.length
          ? `${res.data.message} Restart the app when you can so those open files switch over.`
          : res.data.message,
      });
      setShowMigrateDialog(false); setMigratePath('');
      fetchAll();
      if (isSuperAdmin) fetchStorage();
    } catch (error) {
      const detail = error.response?.data?.detail;
      toast({ variant: 'destructive', title: 'Move failed', description: typeof detail === 'string' ? detail : 'Failed' });
    } finally { setMigrating(false); }
  };

  const formatDate = (d) => {
    if (!d) return '-';
    try { return new Date(d).toLocaleString('en-IN', { day: '2-digit', month: 'short', year: 'numeric', hour: '2-digit', minute: '2-digit' }); }
    catch { return d; }
  };

  const saveBlobResponse = (res, fallbackName) => {
    const blob = new Blob([res.data], { type: 'application/json' });
    const cd = res.headers['content-disposition'] || '';
    const m = cd.match(/filename="?([^";]+)"?/);
    const fname = m ? m[1] : fallbackName;
    const url = URL.createObjectURL(blob);
    const a = document.createElement('a');
    a.href = url;
    a.download = fname;
    document.body.appendChild(a);
    a.click();
    a.remove();
    URL.revokeObjectURL(url);
  };

  // Turn a restore/upload error into either a machine-mismatch recovery prompt
  // or a plain alert. Returns true if it was handled as a mismatch.
  const handleRestoreError = (err, context) => {
    const detail = err.response?.data?.detail;
    if (detail && typeof detail === 'object' && detail.code === 'license_machine_mismatch') {
      setShowRestoreDialog(false);
      setShowUploadDialog(false);
      setRebindInfo({ context, ...detail });
      return true;
    }
    alert(typeof detail === 'string' ? detail : (context === 'upload' ? 'Restore from upload failed' : 'Restore failed'));
    return false;
  };

  const downloadRebindRequest = async () => {
    if (!rebindInfo) return;
    setRebindBusy(true);
    try {
      let res;
      if (rebindInfo.context === 'upload') {
        if (!uploadFile) { toast({ variant: 'destructive', title: 'File missing', description: 'Re-select the .db file and try again.' }); return; }
        const fd = new FormData();
        fd.append('file', uploadFile);
        res = await axios.post('/api/backup/restore-upload/rebind-request', fd, {
          headers: { 'Content-Type': 'multipart/form-data' }, responseType: 'blob',
        });
      } else {
        res = await axios.post('/api/backup/restore/rebind-request', { backup_path: selectedRestore?.path }, { responseType: 'blob' });
      }
      saveBlobResponse(res, 'kthealth_rebind.rebind.json');
      toast({ title: 'Rebind request downloaded', description: 'Send this file to your vendor. They will return a fresh .lic bound to this machine, which you upload in License Management.' });
    } catch (err) {
      let msg = 'Could not generate rebind request';
      try {
        const text = err.response?.data instanceof Blob ? JSON.parse(await err.response.data.text())?.detail : err.response?.data?.detail;
        if (typeof text === 'string') msg = text;
      } catch {}
      toast({ variant: 'destructive', title: 'Failed', description: msg });
    } finally { setRebindBusy(false); }
  };

  const restoreAnyway = async () => {
    if (!rebindInfo) return;
    setRebindBusy(true);
    try {
      let res;
      if (rebindInfo.context === 'upload') {
        if (!uploadFile) { toast({ variant: 'destructive', title: 'File missing', description: 'Re-select the .db file and try again.' }); return; }
        const fd = new FormData();
        fd.append('file', uploadFile);
        fd.append('allow_machine_mismatch', 'true');
        res = await axios.post('/api/backup/restore-upload', fd, { headers: { 'Content-Type': 'multipart/form-data' } });
      } else {
        res = await axios.post('/api/backup/restore', {
          backup_path: selectedRestore?.path,
          backup_type: selectedRestore?.type,
          allow_machine_mismatch: true,
        });
      }
      setRebindInfo(null);
      alert(`${res.data.message}\n\nThe restored license is bound to another machine, so the system is now in a "machine mismatch" state. Log back in as an admin, then upload the rebound .lic in License Management once your vendor returns it.\n\nYou will be logged out now.`);
      localStorage.clear();
      window.location.href = '/';
    } catch (err) {
      alert(typeof err.response?.data?.detail === 'string' ? err.response.data.detail : 'Restore failed');
    } finally { setRebindBusy(false); }
  };

  if (loading) return <div className="flex items-center justify-center p-12"><Loader2 className="w-6 h-6 animate-spin" /></div>;

  const db = systemInfo?.database;
  const config = systemInfo?.config;
  const uploads = systemInfo?.uploads;

  return (
    <div className="space-y-6">
      <div className="flex items-start justify-between gap-3">
        <div>
          <h1 className="text-2xl font-bold">Database & Backup</h1>
          <p className="text-muted-foreground text-sm">Manage your database, backups, and system configuration.</p>
        </div>
        {logErrorsLoaded && logErrors.length > 0 && (
          <Button variant="destructive" size="sm" className="h-8 shrink-0" onClick={() => setShowLogErrors(true)}>
            <ScrollText className="w-3.5 h-3.5 mr-1.5" /> {logErrors.length} log error{logErrors.length === 1 ? '' : 's'}
          </Button>
        )}
      </div>

      {/* Top Row: Database + Config */}
      <div className="grid grid-cols-1 lg:grid-cols-2 gap-4">
        {/* Database Card */}
        {db && (
          <Card>
            <CardHeader className="pb-3">
              <div className="flex items-center justify-between">
                <CardTitle className="flex items-center gap-2 text-base">
                  <Database className="w-4 h-4 text-blue-600" /> Database
                </CardTitle>
                <Button size="sm" variant="outline" className="h-7 text-xs" onClick={() => { setMigratePath(''); setShowMigrateDialog(true); }}>
                  <MapPin className="w-3 h-3 mr-1" /> Move Folder
                </Button>
              </div>
            </CardHeader>
            <CardContent className="space-y-3">
              <div>
                <p className="text-[11px] text-gray-400 uppercase tracking-wider">Location</p>
                <code className="text-xs bg-gray-50 px-2 py-1.5 rounded border block truncate mt-1" title={db.path}>{db.path}</code>
              </div>
              {config?.data_dir && (
                <div>
                  <p className="text-[11px] text-gray-400 uppercase tracking-wider">Data folder</p>
                  <code className="text-xs bg-gray-50 px-2 py-1.5 rounded border block truncate mt-1" title={config.data_dir}>{config.data_dir}</code>
                </div>
              )}
              <div className="grid grid-cols-3 gap-3">
                <div>
                  <p className="text-[11px] text-gray-400 uppercase tracking-wider">Size</p>
                  <p className="text-sm font-semibold mt-0.5 flex items-center gap-1"><HardDrive className="w-3.5 h-3.5 text-gray-400" />{db.size_mb} MB</p>
                </div>
                <div>
                  <p className="text-[11px] text-gray-400 uppercase tracking-wider">Integrity</p>
                  <Badge className={`mt-0.5 text-[10px] ${db.integrity === 'ok' ? 'bg-green-100 text-green-700' : 'bg-red-100 text-red-700'}`}>
                    <ShieldCheck className="w-3 h-3 mr-0.5" />{db.integrity === 'ok' ? 'Healthy' : db.integrity}
                  </Badge>
                </div>
                <div>
                  <p className="text-[11px] text-gray-400 uppercase tracking-wider">Modified</p>
                  <p className="text-xs text-gray-600 mt-0.5">{formatDate(db.last_modified)}</p>
                </div>
              </div>
            </CardContent>
          </Card>
        )}

        {/* Config Card */}
        {config && (
          <Card>
            <CardHeader className="pb-3">
              <CardTitle className="flex items-center gap-2 text-base">
                <Settings className="w-4 h-4 text-gray-600" /> System Configuration
              </CardTitle>
            </CardHeader>
            <CardContent className="space-y-3">
              <div className="grid grid-cols-2 gap-3">
                <div>
                  <p className="text-[11px] text-gray-400 uppercase tracking-wider">Hospital Name</p>
                  <p className="text-sm font-medium mt-0.5">{config.hospital_name || '-'}</p>
                </div>
                <div>
                  <p className="text-[11px] text-gray-400 uppercase tracking-wider">Setup Complete</p>
                  <Badge className={`mt-0.5 text-[10px] ${config.setup_complete ? 'bg-green-100 text-green-700' : 'bg-orange-100 text-orange-700'}`}>
                    {config.setup_complete ? 'Yes' : 'No'}
                  </Badge>
                </div>
              </div>
              <div>
                <p className="text-[11px] text-gray-400 uppercase tracking-wider">Database Path (config)</p>
                <code className="text-xs bg-gray-50 px-2 py-1.5 rounded border block truncate mt-1" title={config.db_path}>{config.db_path || 'Default'}</code>
              </div>
              <div>
                <p className="text-[11px] text-gray-400 uppercase tracking-wider">Backup Locations</p>
                {config.backup_locations?.length > 0 ? (
                  <div className="mt-1 space-y-1">
                    {config.backup_locations.map((loc, i) => (
                      <code key={i} className="text-xs bg-gray-50 px-2 py-1 rounded border block truncate" title={loc}>{loc}</code>
                    ))}
                  </div>
                ) : (
                  <p className="text-xs text-gray-400 mt-0.5">None configured</p>
                )}
              </div>
            </CardContent>
          </Card>
        )}
      </div>

      {canSeeStorage && (
        <Card>
          <CardHeader className="pb-3">
            <div className="flex items-center justify-between gap-2">
              <CardTitle className="flex items-center gap-2 text-base">
                <HardDrive className="w-4 h-4 text-slate-600" /> Data folder storage
              </CardTitle>
              <Button size="sm" variant="outline" className="h-7 text-xs" onClick={fetchStorage} disabled={storageLoading}>
                <RefreshCw className={`w-3 h-3 mr-1 ${storageLoading ? 'animate-spin' : ''}`} /> Refresh
              </Button>
            </div>
          </CardHeader>
          <CardContent className="space-y-3">
            {storageError && <p className="text-sm text-red-600">{storageError}</p>}
            {!storage && storageLoading && (
              <div className="flex items-center gap-2 text-sm text-gray-500"><Loader2 className="w-4 h-4 animate-spin" /> Reading folder…</div>
            )}
            {storage && (
              <>
                <div className="flex flex-wrap items-baseline justify-between gap-2">
                  <code className="text-xs bg-gray-50 px-2 py-1.5 rounded border truncate" title={storage.data_dir}>{storage.data_dir}</code>
                  <p className="text-sm font-semibold">{formatBytes(storage.total_bytes)} <span className="font-normal text-gray-500">· {storage.total_files} file{storage.total_files === 1 ? '' : 's'}</span></p>
                </div>
                {storage.note && <p className="text-xs text-gray-500">{storage.note}</p>}
                {storage.analytics && (
                  <div className="grid gap-3 md:grid-cols-2">
                    <div className="border rounded-lg p-2.5">
                      <p className="text-xs font-semibold text-gray-700 mb-2">Storage by file type</p>
                      <div className="space-y-1.5">
                        {storage.analytics.by_type.map((t) => {
                          const pct = storage.total_bytes ? (t.bytes / storage.total_bytes) * 100 : 0;
                          return (
                            <div key={t.type}>
                              <div className="flex justify-between text-xs">
                                <span>{t.type} <span className="text-gray-400">({t.file_count})</span></span>
                                <span className="tabular-nums">{formatBytes(t.bytes)}</span>
                              </div>
                              <div className="h-1 bg-gray-100 rounded"><div className="h-1 bg-blue-500 rounded" style={{ width: `${Math.min(100, pct)}%` }} /></div>
                            </div>
                          );
                        })}
                      </div>
                    </div>
                    <div className="border rounded-lg p-2.5">
                      <p className="text-xs font-semibold text-gray-700 mb-2">Largest files</p>
                      <div className="space-y-1">
                        {storage.analytics.largest_files.map((f) => (
                          <div key={f.path} className="flex justify-between gap-3 text-xs text-gray-600" title={f.path}>
                            <span className="truncate">{f.name}</span>
                            <span className="tabular-nums shrink-0">{formatBytes(f.bytes)}</span>
                          </div>
                        ))}
                      </div>
                      <div className="mt-2 pt-2 border-t text-[11px] text-gray-500 space-y-0.5">
                        <p>{storage.analytics.modified_last_30_days} file{storage.analytics.modified_last_30_days === 1 ? '' : 's'} changed in the last 30 days</p>
                        {storage.analytics.oldest_file && <p>Oldest: {new Date(storage.analytics.oldest_file).toLocaleDateString()} · Newest: {new Date(storage.analytics.newest_file).toLocaleDateString()}</p>}
                      </div>
                    </div>
                  </div>
                )}
                {storage.entries?.length === 0 ? (
                  <p className="text-sm text-gray-500">The data folder is empty.</p>
                ) : (
                  <div className="space-y-2">
                    {storage.entries.map((entry) => {
                      const pct = storage.total_bytes ? (entry.bytes / storage.total_bytes) * 100 : 0;
                      return (
                        <div key={entry.path} className="border rounded-lg p-2.5">
                          <div className="flex items-center justify-between gap-3">
                            <div className="min-w-0">
                              <div className="text-sm font-medium truncate">
                                {entry.name}
                                {entry.hidden && <Badge className="ml-2 text-[9px] bg-gray-100 text-gray-600">hidden</Badge>}
                                {entry.is_dir && <span className="ml-2 text-[11px] font-normal text-gray-400">{entry.file_count} file{entry.file_count === 1 ? '' : 's'}</span>}
                              </div>
                            </div>
                            <p className="text-sm tabular-nums shrink-0">{formatBytes(entry.bytes)}</p>
                          </div>
                          <div className="mt-1.5 h-1.5 bg-gray-100 rounded">
                            <div className="h-1.5 bg-slate-500 rounded" style={{ width: `${Math.min(100, pct)}%` }} />
                          </div>
                          {entry.children?.length > 0 && (
                            <div className="mt-2 space-y-1 pl-3 border-l">
                              {entry.children.map((child) => (
                                <div key={child.path} className="flex items-center justify-between gap-3 text-xs text-gray-600">
                                  <span className="truncate">
                                    {child.name}
                                    {child.hidden && <span className="ml-1 text-gray-400">hidden</span>}
                                    {child.is_dir && <span className="ml-1 text-gray-400">({child.file_count})</span>}
                                  </span>
                                  <span className="tabular-nums shrink-0">{formatBytes(child.bytes)}</span>
                                </div>
                              ))}
                            </div>
                          )}
                        </div>
                      );
                    })}
                  </div>
                )}
              </>
            )}
          </CardContent>
        </Card>
      )}

      {/* Uploads Card */}
      {uploads && (
        <Card>
          <CardHeader className="pb-3">
            <div className="flex items-center justify-between">
              <CardTitle className="flex items-center gap-2 text-base">
                <Image className="w-4 h-4 text-purple-600" /> Uploaded Files
              </CardTitle>
              <span className="text-xs text-gray-400">{uploads.files.length} file(s) — {uploads.total_size_kb} KB total</span>
            </div>
          </CardHeader>
          <CardContent>
            {uploads.files.length > 0 ? (
              <div className="grid grid-cols-1 sm:grid-cols-2 lg:grid-cols-3 gap-3">
                {uploads.files.map((file, i) => (
                  <div key={i} className="flex items-center gap-3 bg-gray-50 rounded-lg p-3 border">
                    <div className="h-12 w-12 rounded-lg bg-white border flex items-center justify-center overflow-hidden flex-shrink-0">
                      {file.name.match(/\.(png|jpg|jpeg|webp)$/i) ? (
                        <img src={file.url} alt={file.name} className="h-full w-full object-cover" />
                      ) : (
                        <FileText className="w-5 h-5 text-gray-400" />
                      )}
                    </div>
                    <div className="min-w-0 flex-1">
                      <p className="text-xs font-medium truncate" title={file.name}>{file.name}</p>
                      <p className="text-[10px] text-gray-400">{file.size_kb} KB</p>
                      {file.used_by && file.used_by.length > 0 ? (
                        <div className="flex flex-wrap gap-1 mt-1">
                          {file.used_by.map((usage, j) => (
                            <span key={j} className="text-[9px] bg-blue-100 text-blue-700 px-1.5 py-0.5 rounded-full font-medium">{usage}</span>
                          ))}
                        </div>
                      ) : (
                        <span className="text-[9px] text-gray-400 mt-0.5 block">Not in use</span>
                      )}
                    </div>
                  </div>
                ))}
              </div>
            ) : (
              <p className="text-sm text-gray-400 text-center py-4">No files uploaded yet</p>
            )}
            <p className="text-[10px] text-gray-400 mt-3">Directory: <code className="bg-gray-50 px-1 rounded">{uploads.directory}</code></p>
          </CardContent>
        </Card>
      )}

      {/* Scheduled Snapshots */}
      {snapshotStatus && (
        <Card>
          <CardHeader className="pb-3">
            <div className="flex items-center justify-between">
              <CardTitle className="flex items-center gap-2 text-base">
                <Timer className={`w-4 h-4 ${snapshotStatus.running ? 'text-blue-500' : 'text-gray-400'}`} />
                Scheduled Snapshots
              </CardTitle>
              <Badge className={`text-[10px] ${snapshotStatus.running ? 'bg-blue-100 text-blue-700' : 'bg-gray-100 text-gray-600'}`}>
                {snapshotStatus.running ? 'Active' : 'Stopped'}
              </Badge>
            </div>
          </CardHeader>
          <CardContent className="space-y-4">
            <p className="text-sm text-gray-600">
              {snapshotStatus.running
                ? `Taking a DB snapshot every ${snapshotStatus.interval_minutes} minutes. Retaining for ${snapshotStatus.retention_hours} hours.`
                : 'Scheduled snapshots are not running.'}
            </p>

            {/* Config */}
            <div className="flex flex-wrap items-end gap-3">
              <div>
                <Label className="text-xs">Interval</Label>
                <select className="block mt-1 h-9 px-2 border rounded-md text-sm bg-white"
                  value={snapshotStatus.interval_minutes}
                  onChange={async (e) => {
                    const val = parseInt(e.target.value);
                    try {
                      await axios.put('/api/backup/snapshot-config', { interval_minutes: val, retention_hours: snapshotStatus.retention_hours });
                      fetchSnapshotStatus();
                      toast({ title: 'Updated', description: `Interval set to ${val} min` });
                    } catch {}
                  }}>
                  <option value="15">15 min</option>
                  <option value="30">30 min</option>
                  <option value="60">1 hour</option>
                  <option value="120">2 hours</option>
                  <option value="360">6 hours</option>
                </select>
              </div>
              <div>
                <Label className="text-xs">Retention</Label>
                <select className="block mt-1 h-9 px-2 border rounded-md text-sm bg-white"
                  value={snapshotStatus.retention_hours}
                  onChange={async (e) => {
                    const val = parseInt(e.target.value);
                    try {
                      await axios.put('/api/backup/snapshot-config', { interval_minutes: snapshotStatus.interval_minutes, retention_hours: val });
                      fetchSnapshotStatus();
                      toast({ title: 'Updated', description: `Retention set to ${val}h` });
                    } catch {}
                  }}>
                  <option value="24">24 hours</option>
                  <option value="48">48 hours</option>
                  <option value="72">3 days</option>
                  <option value="168">7 days</option>
                  <option value="336">14 days</option>
                  <option value="720">30 days</option>
                </select>
              </div>
              <div className="flex gap-2">
                {snapshotStatus.running ? (
                  <Button size="sm" variant="outline" className="h-9" onClick={async () => {
                    await axios.post('/api/backup/snapshot/stop'); fetchSnapshotStatus();
                    toast({ title: 'Snapshots stopped' });
                  }}>Stop</Button>
                ) : (
                  <Button size="sm" className="h-9" onClick={async () => {
                    await axios.post('/api/backup/snapshot/start'); fetchSnapshotStatus();
                    toast({ title: 'Snapshots started' });
                  }}>Start</Button>
                )}
              </div>
            </div>

            {/* Stats */}
            {snapshotStatus.info && (
              <div className="flex gap-4 text-xs text-gray-500 pt-2 border-t">
                <span>{snapshotStatus.info.total_count} snapshot(s)</span>
                <span>{snapshotStatus.info.total_size_mb} MB total</span>
                {snapshotStatus.last_snapshot && (
                  <span>Last: {formatDate(snapshotStatus.last_snapshot)}</span>
                )}
                {snapshotStatus.last_error && (
                  <span className="text-red-500">Error: {snapshotStatus.last_error}</span>
                )}
              </div>
            )}

            {/* Recent snapshots list */}
            {snapshotStatus.info?.recent?.length > 0 && (
              <div className="max-h-32 overflow-y-auto space-y-1">
                {snapshotStatus.info.recent.map((s, i) => (
                  <div key={i} className="flex items-center justify-between text-xs bg-gray-50 rounded px-2.5 py-1.5 border">
                    <span className="font-mono text-gray-600">{s.filename}</span>
                    <span className="text-gray-400">{s.size_mb} MB — {formatDate(s.created)}</span>
                  </div>
                ))}
              </div>
            )}
          </CardContent>
        </Card>
      )}

      {/* Google Drive Backup */}
      {gdriveStatus && (
      <Card>
        <CardHeader className="pb-3">
          <div className="flex items-center justify-between">
            <CardTitle className="flex items-center gap-2 text-base">
              <Cloud className={`w-4 h-4 ${
                gdriveLive?.healthy || gdriveStatus?.health_status === 'healthy'
                  ? 'text-green-500'
                  : gdriveStatus?.health_status === 'error' || gdriveLive?.healthy === false
                    ? 'text-red-500'
                    : 'text-gray-400'
              }`} />
              Google Drive Backup
            </CardTitle>
            <div className="flex items-center gap-2">
              {gdriveStatus?.running && (
                <Badge className="text-[10px] bg-blue-100 text-blue-700">Thread active</Badge>
              )}
              <Badge className={`text-[10px] ${
                !gdriveStatus?.enabled
                  ? 'bg-gray-100 text-gray-600'
                  : gdriveLive?.healthy || gdriveStatus?.health_status === 'healthy'
                    ? 'bg-green-100 text-green-700'
                    : gdriveStatus?.health_status === 'error' || (gdriveLive && gdriveLive.healthy === false)
                      ? 'bg-red-100 text-red-700'
                      : gdriveStatus?.health_status === 'stale'
                        ? 'bg-amber-100 text-amber-800'
                        : 'bg-gray-100 text-gray-600'
              }`}>
                {!gdriveStatus?.enabled
                  ? 'Not enabled'
                  : gdriveLive?.healthy
                    ? 'Healthy'
                    : gdriveLive && gdriveLive.healthy === false
                      ? 'Unreachable'
                      : gdriveStatus?.health_status === 'healthy'
                        ? 'Healthy'
                        : gdriveStatus?.health_status === 'error'
                          ? 'Error'
                          : gdriveStatus?.health_status === 'stale'
                            ? 'Stale'
                            : 'Waiting'}
              </Badge>
            </div>
          </div>
        </CardHeader>
        <CardContent className="space-y-3">
          {!gdriveStatus?.enabled ? (
            <p className="text-sm text-gray-600">
              Google Drive backup is not enabled on this license. When it is, a daily compressed copy is uploaded automatically.
            </p>
          ) : (
            <>
              <p className="text-sm text-gray-600">
                Daily compressed backup uploaded to Google Drive automatically.
                {gdriveLive?.folder_name && (
                  <span className="text-gray-500"> Folder: <code className="bg-gray-50 px-1 rounded">{gdriveLive.folder_name}</code></span>
                )}
              </p>
              <div className="flex flex-wrap gap-4 text-xs text-gray-500">
                {gdriveStatus.last_sent && <span>Last sent: {gdriveStatus.last_sent}</span>}
                {gdriveLive?.error && <span className="text-red-500">Connection: {gdriveLive.error}</span>}
                {gdriveStatus.last_error && <span className="text-red-500">Last backup error: {gdriveStatus.last_error}</span>}
                {gdriveStatus.health_message && !gdriveStatus.last_error && gdriveStatus.health_status !== 'healthy' && (
                  <span className="text-amber-700">{gdriveStatus.health_message}</span>
                )}
              </div>
              <div className="flex gap-2">
                <Button size="sm" className="h-8" disabled={gdriveBacking} onClick={async () => {
                  setGdriveBacking(true);
                  try {
                    await axios.post('/api/backup/gdrive-backup-now');
                    toast({ title: 'Success', description: 'Backed up to Google Drive' });
                    fetchGdriveStatus();
                    fetchGdriveLive();
                    fetchLogErrors();
                  } catch (err) {
                    toast({ variant: 'destructive', title: 'Failed', description: err.response?.data?.detail || 'Backup failed' });
                    fetchGdriveStatus();
                    fetchLogErrors();
                  } finally { setGdriveBacking(false); }
                }}>
                  {gdriveBacking ? <><Loader2 className="w-3.5 h-3.5 mr-1.5 animate-spin" /> Uploading...</> : <><Cloud className="w-3.5 h-3.5 mr-1.5" /> Backup Now</>}
                </Button>
                <Button size="sm" variant="outline" className="h-8" disabled={gdriveChecking} onClick={fetchGdriveLive}>
                  {gdriveChecking ? <><Loader2 className="w-3.5 h-3.5 mr-1.5 animate-spin" /> Checking...</> : <><ShieldCheck className="w-3.5 h-3.5 mr-1.5" /> Check connection</>}
                </Button>
              </div>
            </>
          )}
        </CardContent>
      </Card>
      )}

      {/* Mirror Status + Manual Backup Row */}
      <div className="grid grid-cols-1 lg:grid-cols-2 gap-4">
        {/* Mirror Status */}
        {mirrorStatus && (
          <Card>
            <CardHeader className="pb-3">
              <div className="flex items-center justify-between">
                <CardTitle className="flex items-center gap-2 text-base">
                  <RefreshCw className={`w-4 h-4 ${mirrorStatus.running ? 'animate-spin text-green-500' : 'text-gray-400'}`} />
                  Mirror Backup
                </CardTitle>
                <Badge className={`text-[10px] ${mirrorStatus.running ? 'bg-green-100 text-green-700' : 'bg-gray-100 text-gray-600'}`}>
                  {mirrorStatus.running ? 'Active' : 'Stopped'}
                </Badge>
              </div>
            </CardHeader>
            <CardContent>
              <div className="space-y-2">
                <p className="text-sm text-gray-600">
                  {mirrorStatus.running ? 'Mirroring every 60 seconds.' : 'Not running. Add backup locations to enable.'}
                </p>
                {mirrorStatus.last_sync && (
                  <p className="text-xs text-gray-400">Last sync: {formatDate(mirrorStatus.last_sync)}</p>
                )}
                {mirrorStatus.last_error && (
                  <p className="text-xs text-red-500">Error: {mirrorStatus.last_error}</p>
                )}
                <div className="flex gap-2 pt-1">
                  {mirrorStatus.running ? (
                    <Button size="sm" variant="outline" className="h-7 text-xs" onClick={async () => {
                      await axios.post('/api/backup/mirror/stop'); fetchMirrorStatus();
                      toast({ title: 'Mirror stopped' });
                    }}>Stop</Button>
                  ) : (
                    <Button size="sm" className="h-7 text-xs" onClick={async () => {
                      await axios.post('/api/backup/mirror/start'); fetchMirrorStatus();
                      toast({ title: 'Mirror started' });
                    }}>Start</Button>
                  )}
                </div>
              </div>
            </CardContent>
          </Card>
        )}

        {/* Run Backup */}
        <Card>
          <CardHeader className="pb-3">
            <CardTitle className="flex items-center gap-2 text-base">
              <Play className="w-4 h-4 text-blue-600" /> Manual Backup
            </CardTitle>
          </CardHeader>
          <CardContent className="space-y-3">
            <p className="text-sm text-gray-600">Creates a timestamped copy in each backup location.</p>
            <Button onClick={runBackup} disabled={backing || locations.length === 0} size="sm">
              {backing ? <><Loader2 className="w-3.5 h-3.5 mr-1.5 animate-spin" /> Backing up...</> : <><Play className="w-3.5 h-3.5 mr-1.5" /> Run Backup Now</>}
            </Button>
            {backupResult && (
              <div className="space-y-1.5 mt-2">
                <p className="text-xs font-medium">File: <code className="bg-gray-100 px-1 rounded">{backupResult.backup_file}</code></p>
                {backupResult.results?.map((r, i) => (
                  <div key={i} className={`flex items-center gap-1.5 text-xs p-1.5 rounded ${r.success ? 'bg-green-50 text-green-700' : 'bg-red-50 text-red-700'}`}>
                    {r.success ? <CheckCircle2 className="w-3.5 h-3.5" /> : <AlertCircle className="w-3.5 h-3.5" />}
                    <span className="truncate">{r.message}</span>
                  </div>
                ))}
              </div>
            )}
          </CardContent>
        </Card>
      </div>

      {/* Backup Locations */}
      <Card>
        <CardHeader className="pb-3">
          <CardTitle className="flex items-center gap-2 text-base">
            <FolderSync className="w-4 h-4" /> Backup Locations
          </CardTitle>
        </CardHeader>
        <CardContent className="space-y-3">
          <div className="flex gap-2">
            <Input value={newPath} onChange={(e) => setNewPath(e.target.value)} placeholder="E:\Backups\KTHEALTHERP or network path"
              onKeyDown={(e) => { if (e.key === 'Enter') { e.preventDefault(); addLocation(); } }}
              data-nav-skip className="h-9" />
            <Button variant="outline" onClick={() => browseFolder(setNewPath)} disabled={browsing} className="h-9">
              <FolderOpen className="w-4 h-4 mr-1" /> {browsing ? '...' : 'Browse'}
            </Button>
            <Button onClick={addLocation} disabled={!newPath.trim()} className="h-9">
              <Plus className="w-4 h-4 mr-1" /> Add
            </Button>
          </div>
          {locations.length > 0 ? (
            <div className="space-y-1.5">
              {locations.map((loc, i) => (
                <div key={i} className="flex items-center justify-between bg-gray-50 rounded-lg px-3 py-2 border">
                  <code className="text-xs truncate">{loc}</code>
                  <button onClick={() => { const updated = locations.filter((_, j) => j !== i); saveLocations(updated); }}
                    className="text-gray-400 hover:text-red-500 ml-2 flex-shrink-0"><X className="w-3.5 h-3.5" /></button>
                </div>
              ))}
            </div>
          ) : (
            <p className="text-sm text-gray-400 text-center py-3">No backup locations configured.</p>
          )}
        </CardContent>
      </Card>

      {/* Restore from Backup */}
      <Card>
        <CardHeader className="pb-3">
          <div className="flex items-center justify-between">
            <CardTitle className="flex items-center gap-2 text-base">
              <RotateCcw className="w-4 h-4 text-amber-600" /> Restore Database
            </CardTitle>
            <div className="flex items-center gap-2">
              <Button size="sm" variant="outline" className="h-7 text-xs"
                onClick={() => { setUploadFile(null); setShowUploadDialog(true); }}>
                <Upload className="w-3 h-3 mr-1" /> Upload .db file
              </Button>
              <Button size="sm" variant="outline" className="h-7 text-xs" onClick={fetchRestorePoints}>
                <RefreshCw className="w-3 h-3 mr-1" /> Refresh
              </Button>
            </div>
          </div>
        </CardHeader>
        <CardContent className="space-y-3">
          <p className="text-sm text-gray-600">Restore your database from a previous backup, or upload a .db backup file from disk. A safety backup is created automatically before restoring.</p>
          {restorePoints.length > 0 ? (
            <div className="max-h-48 overflow-y-auto space-y-1.5">
              {restorePoints.map((rp, i) => (
                <div key={i} className="flex items-center justify-between bg-gray-50 rounded-lg px-3 py-2 border text-xs">
                  <div className="flex items-center gap-2 min-w-0 flex-1">
                    <Badge className={`text-[9px] shrink-0 ${
                      rp.type === 'manual' ? 'bg-blue-100 text-blue-700' :
                      rp.type === 'snapshot' ? 'bg-purple-100 text-purple-700' :
                      'bg-green-100 text-green-700'
                    }`}>{rp.type}</Badge>
                    <span className="font-mono text-gray-600 truncate">{rp.filename}</span>
                    <span className="text-gray-400 shrink-0">{rp.size_mb} MB</span>
                    <span className="text-gray-400 shrink-0">{formatDate(rp.created)}</span>
                    {rp.has_uploads && <Badge className="text-[8px] bg-gray-200 text-gray-600">+uploads</Badge>}
                  </div>
                  <Button size="sm" variant="ghost" className="h-6 text-[10px] text-amber-600 hover:text-amber-800 hover:bg-amber-50 px-2 shrink-0 ml-2"
                    onClick={() => { setSelectedRestore(rp); setShowRestoreDialog(true); }}>
                    Restore
                  </Button>
                </div>
              ))}
            </div>
          ) : (
            <p className="text-sm text-gray-400 text-center py-3">No backup files found. Run a backup first.</p>
          )}
        </CardContent>
      </Card>

      {/* Restore Confirmation Dialog */}
      <Dialog open={showRestoreDialog} onOpenChange={setShowRestoreDialog}>
        <DialogContent className="max-w-md">
          <DialogHeader>
            <DialogTitle className="flex items-center gap-2">
              <AlertTriangle className="h-5 w-5 text-amber-500" /> Confirm Restore
            </DialogTitle>
          </DialogHeader>
          <div className="space-y-4">
            <div className="bg-red-50 border border-red-200 rounded-lg p-3 text-sm text-red-800">
              <p className="font-semibold">This will replace ALL current data.</p>
              <p className="mt-1 text-xs">A pre-restore backup will be saved automatically. All users will need to re-login after restore.</p>
            </div>
            {selectedRestore && (
              <div className="bg-gray-50 rounded-lg p-3 space-y-1 text-sm">
                <div className="flex justify-between">
                  <span className="text-gray-500">Source</span>
                  <Badge className={`text-[10px] ${
                    selectedRestore.type === 'manual' ? 'bg-blue-100 text-blue-700' :
                    selectedRestore.type === 'snapshot' ? 'bg-purple-100 text-purple-700' :
                    'bg-green-100 text-green-700'
                  }`}>{selectedRestore.type} backup</Badge>
                </div>
                <div className="flex justify-between">
                  <span className="text-gray-500">File</span>
                  <span className="font-mono text-xs">{selectedRestore.filename}</span>
                </div>
                <div className="flex justify-between">
                  <span className="text-gray-500">Date</span>
                  <span>{formatDate(selectedRestore.created)}</span>
                </div>
                <div className="flex justify-between">
                  <span className="text-gray-500">Size</span>
                  <span>{selectedRestore.size_mb} MB</span>
                </div>
                <div className="flex justify-between">
                  <span className="text-gray-500">Includes uploads</span>
                  <span>{selectedRestore.has_uploads ? 'Yes' : 'No'}</span>
                </div>
              </div>
            )}
            <div className="flex justify-end gap-2 pt-2 border-t">
              <Button variant="outline" onClick={() => setShowRestoreDialog(false)}>Cancel</Button>
              <Button variant="destructive" disabled={restoring}
                onClick={async () => {
                  setRestoring(true);
                  try {
                    const res = await axios.post('/api/backup/restore', {
                      backup_path: selectedRestore.path,
                      backup_type: selectedRestore.type,
                    });
                    setShowRestoreDialog(false);
                    alert(`${res.data.message}\n\nPre-restore backup: ${res.data.pre_restore_backup || 'none'}\nUploads restored: ${res.data.uploads_restored ? 'Yes' : 'No'}\n\nYou will be logged out now.`);
                    localStorage.clear();
                    window.location.href = '/';
                  } catch (err) {
                    handleRestoreError(err, 'restore');
                  } finally { setRestoring(false); }
                }}>
                {restoring ? <><Loader2 className="w-4 h-4 mr-1 animate-spin" /> Restoring...</> : 'Restore Database'}
              </Button>
            </div>
          </div>
        </DialogContent>
      </Dialog>

      {/* Upload .db Restore Dialog */}
      <Dialog open={showUploadDialog} onOpenChange={(open) => { if (!uploadingRestore) setShowUploadDialog(open); }}>
        <DialogContent className="max-w-md">
          <DialogHeader>
            <DialogTitle className="flex items-center gap-2">
              <Upload className="h-5 w-5 text-amber-500" /> Restore from uploaded .db file
            </DialogTitle>
          </DialogHeader>
          <div className="space-y-4">
            <div className="bg-red-50 border border-red-200 rounded-lg p-3 text-sm text-red-800">
              <p className="font-semibold">This will replace ALL current data.</p>
              <p className="mt-1 text-xs">A pre-restore backup is saved automatically before the swap. All users will be logged out after restore.</p>
            </div>
            <div className="space-y-2">
              <Label className="text-xs">Backup database file (.db)</Label>
              <Input type="file" accept=".db,application/octet-stream"
                onChange={(e) => setUploadFile(e.target.files?.[0] || null)} disabled={uploadingRestore} />
              {uploadFile && (
                <div className="text-xs text-gray-600 bg-gray-50 rounded p-2">
                  <div className="font-mono truncate">{uploadFile.name}</div>
                  <div className="text-gray-400">{(uploadFile.size / (1024 * 1024)).toFixed(2)} MB</div>
                </div>
              )}
            </div>
            <div className="flex justify-end gap-2 pt-2 border-t">
              <Button variant="outline" disabled={uploadingRestore} onClick={() => setShowUploadDialog(false)}>Cancel</Button>
              <Button variant="destructive" disabled={!uploadFile || uploadingRestore}
                onClick={async () => {
                  if (!uploadFile) return;
                  setUploadingRestore(true);
                  try {
                    const fd = new FormData();
                    fd.append('file', uploadFile);
                    const res = await axios.post('/api/backup/restore-upload', fd, {
                      headers: { 'Content-Type': 'multipart/form-data' },
                    });
                    setShowUploadDialog(false);
                    alert(`${res.data.message}\n\nPre-restore backup: ${res.data.pre_restore_backup || 'none'}\nUploads restored: ${res.data.uploads_restored ? 'Yes' : 'No'}\n\nYou will be logged out now.`);
                    localStorage.clear();
                    window.location.href = '/';
                  } catch (err) {
                    handleRestoreError(err, 'upload');
                  } finally { setUploadingRestore(false); }
                }}>
                {uploadingRestore ? <><Loader2 className="w-4 h-4 mr-1 animate-spin" /> Uploading & Restoring...</> : 'Upload & Restore'}
              </Button>
            </div>
          </div>
        </DialogContent>
      </Dialog>

      {/* Machine-mismatch recovery Dialog */}
      <Dialog open={!!rebindInfo} onOpenChange={(open) => { if (!open && !rebindBusy) setRebindInfo(null); }}>
        <DialogContent className="max-w-lg">
          <DialogHeader>
            <DialogTitle className="flex items-center gap-2">
              <AlertTriangle className="h-5 w-5 text-amber-500" /> License is from another machine
            </DialogTitle>
          </DialogHeader>
          <div className="space-y-4">
            <div className="bg-amber-50 border border-amber-200 rounded-lg p-3 text-sm text-amber-800">
              <p>{rebindInfo?.message || 'This backup carries a license bound to a different machine.'}</p>
            </div>
            <div className="bg-gray-50 rounded-lg p-3 space-y-1 text-xs">
              <div className="flex items-center gap-1"><Cpu className="w-3 h-3" /> License machine: <code>{rebindInfo?.license_machine_id || 'unknown'}</code></div>
              <div className="flex items-center gap-1"><Cpu className="w-3 h-3" /> This machine: <code>{rebindInfo?.current_machine_id || '-'}</code></div>
            </div>
            <div className="text-sm text-gray-600 space-y-2">
              <p><strong>Recommended:</strong> download a rebind request and send it to your vendor. They return a fresh <code>.lic</code> bound to this machine, which you upload under License Management.</p>
              <p>Or <strong>restore anyway</strong> to load this data now — the system will run in a "machine mismatch" state (admins can still log in) until you upload the rebound license.</p>
            </div>
            <div className="flex flex-col sm:flex-row justify-end gap-2 pt-2 border-t">
              <Button variant="outline" disabled={rebindBusy} onClick={() => setRebindInfo(null)}>Cancel</Button>
              <Button variant="outline" disabled={rebindBusy} onClick={restoreAnyway}>
                {rebindBusy ? <><Loader2 className="w-4 h-4 mr-1 animate-spin" /> Working...</> : <><RotateCcw className="w-4 h-4 mr-1" /> Restore anyway</>}
              </Button>
              <Button disabled={rebindBusy} onClick={downloadRebindRequest}>
                {rebindBusy ? <><Loader2 className="w-4 h-4 mr-1 animate-spin" /> Working...</> : <><Download className="w-4 h-4 mr-1" /> Download Rebind Request</>}
              </Button>
            </div>
          </div>
        </DialogContent>
      </Dialog>

      {/* Migrate Dialog */}
      <Dialog open={showMigrateDialog} onOpenChange={setShowMigrateDialog}>
        <DialogContent className="max-w-lg">
          <DialogHeader>
            <DialogTitle className="flex items-center gap-2"><MapPin className="h-5 w-5" /> Move Data Folder</DialogTitle>
          </DialogHeader>
          <div className="space-y-4">
            <div className="bg-amber-50 border border-amber-200 rounded-lg p-3 text-sm text-amber-800">
              This moves the whole data folder — the database, uploads, logs, and the small state files — into the folder you choose. The app keeps using that folder after the move. A file the server still has open stays in the old place until you restart.
            </div>
            {(config?.data_dir || db) && (
              <div>
                <p className="text-xs text-gray-500 mb-1">Current data folder</p>
                <code className="text-sm bg-gray-50 px-2 py-1 rounded border block truncate">{config?.data_dir || db.path}</code>
              </div>
            )}
            <div>
              <Label>New Folder</Label>
              <div className="flex gap-2 mt-1">
                <Input value={migratePath} onChange={(e) => setMigratePath(e.target.value)} placeholder="D:\KTHealthData" />
                <Button variant="outline" onClick={async () => {
                  setMigrateBrowsing(true);
                  try { const res = await fetch('/api/backup/browse-folder'); const data = await res.json(); if (data.path) setMigratePath(data.path); } catch {} finally { setMigrateBrowsing(false); }
                }} disabled={migrateBrowsing}>
                  <FolderOpen className="w-4 h-4 mr-1" /> {migrateBrowsing ? '...' : 'Browse'}
                </Button>
              </div>
              <p className="text-xs text-gray-400 mt-1">Choose an empty folder. The data files are placed directly inside it.</p>
            </div>
            <div className="flex justify-end gap-2 pt-2 border-t">
              <Button variant="outline" onClick={() => setShowMigrateDialog(false)}>Cancel</Button>
              <Button onClick={handleMigrate} disabled={migrating || !migratePath.trim()}>
                {migrating ? <><Loader2 className="w-4 h-4 mr-1 animate-spin" /> Moving...</> : 'Move Data Folder'}
              </Button>
            </div>
          </div>
        </DialogContent>
      </Dialog>

      {/* Backup log errors popup */}
      <Dialog open={showLogErrors} onOpenChange={(open) => { if (open) setShowLogErrors(true); else dismissLogErrors(); }}>
        <DialogContent className="max-w-2xl">
          <DialogHeader>
            <DialogTitle className="flex items-center gap-2">
              <AlertTriangle className="h-5 w-5 text-red-500" /> Backup errors
            </DialogTitle>
            <DialogDescription>
              Recent backup-related failures from the server log ({logErrors.length} shown).
            </DialogDescription>
          </DialogHeader>
          <div className="space-y-3">
            {logErrors.length === 0 ? (
              <p className="text-sm text-gray-500">No backup errors in the log.</p>
            ) : (
              <div className="max-h-80 overflow-y-auto space-y-2">
                {logErrors.map((err, i) => (
                  <div key={i} className="bg-red-50 border border-red-100 rounded-lg p-2.5 text-xs">
                    <div className="flex items-center gap-2 text-red-800 mb-1">
                      <Badge className="text-[9px] bg-red-100 text-red-700">{err.source || 'backup'}</Badge>
                      {err.timestamp && <span className="text-gray-500">{formatDate(err.timestamp)}</span>}
                      {err.file && err.file !== 'current' && <span className="text-gray-400">{err.file}.log</span>}
                    </div>
                    <p className="text-red-900 whitespace-pre-wrap break-words font-mono">{err.message}</p>
                  </div>
                ))}
              </div>
            )}
            <div className="flex justify-end gap-2 pt-2 border-t">
              <Button variant="outline" size="sm" onClick={() => fetchLogErrors()}>
                <RefreshCw className="w-3.5 h-3.5 mr-1.5" /> Refresh
              </Button>
              <Button size="sm" onClick={dismissLogErrors}>Dismiss</Button>
            </div>
          </div>
        </DialogContent>
      </Dialog>
    </div>
  );
};

export default BackupManagement;
