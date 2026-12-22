import React, { useState, useEffect, useCallback, useRef } from 'react';
import { Card, CardContent, CardHeader, CardTitle } from '../../components/ui/card';
import { Button } from '../../components/ui/button';
import { Badge } from '../../components/ui/badge';
import { useToast } from '../../hooks/use-toast';
import axios from 'axios';
import {
  DownloadCloud, RefreshCw, CheckCircle2, AlertTriangle, Loader2,
  Upload, Rocket, ShieldCheck, PowerOff, Undo2,
} from 'lucide-react';
import brand from '../../brand';

const fmtBytes = (n) => {
  const b = Number(n) || 0;
  if (b < 1024) return `${b} B`;
  if (b < 1024 * 1024) return `${(b / 1024).toFixed(0)} KB`;
  return `${(b / (1024 * 1024)).toFixed(1)} MB`;
};

const fmtWhen = (iso) => {
  if (!iso) return '';
  const d = new Date(iso);
  if (Number.isNaN(d.getTime())) return String(iso).slice(0, 16).replace('T', ' ');
  return d.toLocaleString();
};

const SoftwareUpdate = () => {
  const { toast } = useToast();
  const [info, setInfo] = useState(null);        // /update/check result
  const [checking, setChecking] = useState(false);
  const [status, setStatus] = useState(null);     // /update/status result
  const [applying, setApplying] = useState(false);
  const [confirmOpen, setConfirmOpen] = useState(false);
  const [restoreSaved, setRestoreSaved] = useState(false);
  const [applyMode, setApplyMode] = useState('upgrade');
  const [shutdownConfirm, setShutdownConfirm] = useState(false);
  const [shuttingDown, setShuttingDown] = useState(false);

  // Offline path
  const [offInstaller, setOffInstaller] = useState(null);
  const [offManifest, setOffManifest] = useState(null);
  const [offBusy, setOffBusy] = useState(false);
  const installerRef = useRef(null);
  const manifestRef = useRef(null);

  const pollRef = useRef(null);

  const fetchStatus = useCallback(async () => {
    try {
      const res = await axios.get('/api/system/update/status');
      setStatus(res.data);
      return res.data;
    } catch {
      return null;
    }
  }, []);

  const runCheck = useCallback(async () => {
    setChecking(true);
    try {
      const res = await axios.get('/api/system/update/check', { timeout: 90000 });
      setInfo(res.data);
    } catch (err) {
      const d = err.response?.data?.detail;
      toast({
        variant: 'destructive', title: 'Update check failed',
        description: typeof d === 'string' ? d : 'Could not check for updates',
      });
    } finally {
      setChecking(false);
    }
  }, [toast]);

  // Auto-check + pick up any in-progress download on mount.
  useEffect(() => {
    runCheck();
    fetchStatus();
  }, [runCheck, fetchStatus]);

  // Poll status while a download/verify is in flight.
  useEffect(() => {
    const active = status && (status.state === 'downloading' || status.state === 'verifying');
    if (active && !pollRef.current) {
      pollRef.current = setInterval(fetchStatus, 1500);
    } else if (!active && pollRef.current) {
      clearInterval(pollRef.current);
      pollRef.current = null;
    }
    return () => {
      if (pollRef.current) { clearInterval(pollRef.current); pollRef.current = null; }
    };
  }, [status, fetchStatus]);

  const startDownload = async (version) => {
    try {
      const res = await axios.post(
        '/api/system/update/download',
        version ? { version } : {},
        { timeout: 90000 },
      );
      if (!res.data?.started) {
        toast({ variant: 'destructive', title: 'Cannot download',
                description: res.data?.reason || 'Download did not start' });
        return;
      }
      setStatus({
        state: 'downloading', bytes: 0, total: 0,
        version: res.data.version || version || null,
        relation: res.data.relation || null,
      });
      fetchStatus();
    } catch (err) {
      const d = err.response?.data?.detail;
      toast({ variant: 'destructive', title: 'Download failed',
              description: typeof d === 'string' ? d : 'Could not start download' });
    }
  };

  const openConfirm = () => {
    const rollback = status?.relation === 'older';
    setRestoreSaved(rollback);
    setConfirmOpen(true);
  };

  const applyUpdate = async () => {
    const rollback = status?.relation === 'older';
    setConfirmOpen(false);
    setApplyMode(rollback || restoreSaved ? 'rollback' : 'upgrade');
    setApplying(true);
    try {
      // Snapshot + the Windows permission prompt can outlast the default 10s.
      await axios.post('/api/system/update/apply', {
        restore_snapshot: rollback ? true : restoreSaved,
      }, { timeout: 0 });
      // Backend exits ~2s later — the app will restart. Connection drops here.
    } catch (err) {
      const d = err.response?.data?.detail;
      setApplying(false);
      toast({ variant: 'destructive', title: 'Update could not be applied',
              description: typeof d === 'string' ? d : 'Failed to apply update' });
    }
  };

  const submitOffline = async () => {
    if (!offInstaller || !offManifest) {
      toast({ variant: 'destructive', title: 'Both files required',
              description: 'Select the installer .exe and the manifest.json' });
      return;
    }
    setOffBusy(true);
    try {
      const fd = new FormData();
      fd.append('installer', offInstaller);
      fd.append('manifest', offManifest);
      const res = await axios.post('/api/system/update/upload', fd, {
        headers: { 'Content-Type': 'multipart/form-data' },
        timeout: 0,
      });
      toast({ title: 'Update staged',
              description: `Version ${res.data?.version} verified and ready to install.` });
      setOffInstaller(null); setOffManifest(null);
      if (installerRef.current) installerRef.current.value = '';
      if (manifestRef.current) manifestRef.current.value = '';
      fetchStatus();
    } catch (err) {
      const d = err.response?.data?.detail;
      toast({ variant: 'destructive', title: 'Upload rejected',
              description: typeof d === 'string' ? d : 'Could not stage the update' });
    } finally {
      setOffBusy(false);
    }
  };

  const shutdownServer = async () => {
    setShutdownConfirm(false);
    setShuttingDown(true);
    try {
      await axios.post('/api/system/shutdown');
      // Backend hard-exits ~1s later; the connection drops shortly after.
    } catch {
      // The process may exit before the response arrives — expected.
    }
  };

  const st = status?.state || 'idle';
  const isReady = st === 'ready';
  const isDownloading = st === 'downloading' || st === 'verifying';
  const pct = status?.total > 0 ? Math.min(100, Math.round((status.bytes / status.total) * 100)) : 0;

  if (applying) {
    return (
      <div className="max-w-2xl mx-auto p-6">
        <Card>
          <CardContent className="py-12 text-center space-y-3">
            <Loader2 className="h-10 w-10 mx-auto animate-spin text-primary" />
            <h2 className="text-lg font-semibold">
              {applyMode === 'rollback' ? 'Restoring version…' : 'Installing update…'}
            </h2>
            <p className="text-sm text-gray-600">
              {applyMode === 'rollback'
                ? 'The saved database is being put back, then the application will close and restart on the selected version. This page will lose its connection — wait about a minute, then reload it.'
                : 'The application will close and restart automatically. This page will lose its connection — wait about a minute, then reload it.'}
            </p>
          </CardContent>
        </Card>
      </div>
    );
  }

  if (shuttingDown) {
    return (
      <div className="max-w-2xl mx-auto p-6">
        <Card>
          <CardContent className="py-12 text-center space-y-3">
            <PowerOff className="h-10 w-10 mx-auto text-red-600" />
            <h2 className="text-lg font-semibold">Server is shutting down…</h2>
            <p className="text-sm text-gray-600">
              {brand.displayName} has stopped. To use it again, start it from the
              desktop or Start Menu icon on the server computer.
            </p>
          </CardContent>
        </Card>
      </div>
    );
  }

  return (
    <div className="max-w-3xl mx-auto p-6 space-y-5">
      <div>
        <h1 className="text-xl font-semibold">Software Update</h1>
        <p className="text-sm text-gray-500">
          Choose a signed version to install. Each update saves a copy of the
          database first. An older version can be restored only while that copy
          is kept — the latest three copies are stored.
        </p>
      </div>

      {/* Current version + check */}
      <Card>
        <CardHeader>
          <CardTitle className="flex items-center gap-2 text-base">
            <ShieldCheck className="h-5 w-5 text-primary" /> Installed version
          </CardTitle>
        </CardHeader>
        <CardContent className="space-y-3">
          <div className="flex items-center justify-between">
            <div className="text-sm">
              Current version:{' '}
              <span className="font-mono font-semibold">{info?.current_version || '—'}</span>
            </div>
            <Button variant="outline" size="sm" onClick={runCheck} disabled={checking}>
              {checking ? <Loader2 className="h-4 w-4 mr-1 animate-spin" />
                        : <RefreshCw className="h-4 w-4 mr-1" />}
              Check for updates
            </Button>
          </div>

          {info?.error && (
            <div className="flex items-start gap-2 bg-amber-50 border border-amber-200 rounded p-2 text-xs text-amber-900">
              <AlertTriangle className="h-4 w-4 mt-0.5 shrink-0" />
              <span>{info.error}</span>
            </div>
          )}

          {info?.catalog_warning && (
            <div className="flex items-start gap-2 bg-amber-50 border border-amber-200 rounded p-2 text-xs text-amber-900">
              <AlertTriangle className="h-4 w-4 mt-0.5 shrink-0" />
              <span>{info.catalog_warning}</span>
            </div>
          )}

          {info && !info.error && !info.update_available && (
            <div className="flex items-center gap-2 bg-green-50 border border-green-200 rounded p-2 text-xs text-green-900">
              <CheckCircle2 className="h-4 w-4" />
              {(info.releases || []).some((rel) => rel.relation === 'newer')
                ? 'You are on the latest stable version. A pre-release is listed below.'
                : 'You are on the latest version.'}
            </div>
          )}
        </CardContent>
      </Card>

      {/* Published versions — install a newer build, or roll back to one
          whose database copy is still saved. */}
      <Card>
        <CardHeader>
          <CardTitle className="flex items-center gap-2 text-base">
            <DownloadCloud className="h-5 w-5 text-primary" /> Versions
          </CardTitle>
        </CardHeader>
        <CardContent className="space-y-3">
          {isDownloading && (
            <div className="space-y-1">
              <div className="h-2 bg-gray-200 rounded overflow-hidden">
                <div className="h-full bg-primary transition-all" style={{ width: `${pct}%` }} />
              </div>
              <p className="text-xs text-gray-500">
                {st === 'verifying'
                  ? `Verifying ${status?.version ? 'v' + status.version : 'download'}…`
                  : `Downloading ${status?.version ? 'v' + status.version : ''}… ${fmtBytes(status?.bytes)}${status?.total ? ' / ' + fmtBytes(status.total) : ''} (${pct}%)`}
              </p>
            </div>
          )}

          {st === 'error' && (
            <div className="flex items-start gap-2 bg-red-50 border border-red-200 rounded p-2 text-xs text-red-800">
              <AlertTriangle className="h-4 w-4 mt-0.5 shrink-0" />
              <span>{status?.error || 'Download failed'}</span>
            </div>
          )}

          {isReady && (
            <div className="flex items-center gap-2">
              <div className="flex-1 flex items-center gap-2 text-xs text-green-800">
                <CheckCircle2 className="h-4 w-4" />
                {status?.relation === 'older' ? 'Rollback' : 'Update'} {status?.version} verified and ready.
              </div>
              <Button onClick={openConfirm}>
                {status?.relation === 'older'
                  ? <Undo2 className="h-4 w-4 mr-1" />
                  : <Rocket className="h-4 w-4 mr-1" />}
                {status?.relation === 'older' ? 'Roll back & Restart' : 'Install & Restart'}
              </Button>
            </div>
          )}

          {(info?.releases || []).length === 0 && info && !checking && (
            <p className="text-xs text-gray-500">
              {info?.error
                ? 'Versions will appear here once the update server can be reached.'
                : 'No signed releases were found.'}
            </p>
          )}

          {(info?.releases || []).length > 0 && (
          <div className="divide-y border rounded">
            {(info?.releases || []).map((rel) => {
              const canRollback = rel.relation === 'older' && rel.snapshot_available;
              return (
                <div key={rel.version} className="p-3 space-y-2">
                  <div className="flex items-start justify-between gap-3">
                    <div className="space-y-1">
                      <div className="flex flex-wrap items-center gap-1.5">
                        <span className="font-mono text-sm font-semibold">v{rel.version}</span>
                        {rel.relation === 'current' && <Badge variant="secondary">Installed</Badge>}
                        {rel.relation === 'newer' && <Badge>Newer</Badge>}
                        {rel.relation === 'older' && <Badge variant="outline">Older</Badge>}
                        {rel.prerelease && <Badge variant="outline">Pre-release</Badge>}
                        {rel.relation === 'newer' && rel.mandatory && (
                          <Badge variant="destructive">Required</Badge>
                        )}
                      </div>
                      {rel.released_at && (
                        <p className="text-xs text-gray-500">Released {rel.released_at}</p>
                      )}
                      {rel.snapshot_available && rel.relation !== 'current' && (
                        <p className="text-xs text-gray-500">
                          Saved database {fmtWhen(rel.snapshot_taken_at)}
                        </p>
                      )}
                      {rel.relation === 'older' && !rel.snapshot_available && (
                        <p className="text-xs text-amber-800">
                          No saved database — this version cannot be restored
                        </p>
                      )}
                    </div>
                    {rel.relation === 'newer' && (
                      <Button size="sm" variant="outline" disabled={isDownloading}
                              onClick={() => startDownload(rel.version)}>
                        <DownloadCloud className="h-4 w-4 mr-1" /> Download
                      </Button>
                    )}
                    {canRollback && (
                      <Button size="sm" variant="outline" disabled={isDownloading}
                              onClick={() => startDownload(rel.version)}>
                        <Undo2 className="h-4 w-4 mr-1" /> Download rollback
                      </Button>
                    )}
                  </div>
                  {rel.release_notes && (
                    <details className="text-xs">
                      <summary className="cursor-pointer text-gray-600">Release notes</summary>
                      <div className="mt-1 bg-gray-50 border rounded p-2 whitespace-pre-wrap max-h-40 overflow-y-auto">
                        {rel.release_notes}
                      </div>
                    </details>
                  )}
                </div>
              );
            })}
          </div>
          )}
        </CardContent>
      </Card>

      {/* Confirm dialog (inline) */}
      {confirmOpen && (
        <div className="fixed inset-0 bg-black/40 flex items-center justify-center z-50">
          <Card className="max-w-md mx-4">
            <CardHeader>
              <CardTitle className="text-base">
                {status?.relation === 'older'
                  ? `Roll back to v${status?.version}?`
                  : `Install v${status?.version || ''} now?`}
              </CardTitle>
            </CardHeader>
            <CardContent className="space-y-3 text-sm">
              {status?.relation === 'older' ? (
                <p>
                  Version {status?.version} will be installed and the hospital
                  database will be replaced with the copy saved
                  {status?.snapshot_taken_at
                    ? ` on ${fmtWhen(status.snapshot_taken_at)}, from when that version was last running`
                    : ''}.
                  Records entered after that copy are not in the restored database. A copy of
                  the database as it is now is saved first.
                </p>
              ) : (
                <p>
                  The application will close, version {status?.version} will
                  install, and it will restart. A copy of the current database
                  is saved first so this version can be restored later.
                </p>
              )}
              {status?.relation === 'newer' && status?.snapshot_taken_at && (
                <label className="flex items-start gap-2 text-xs">
                  <input
                    type="checkbox"
                    className="mt-0.5"
                    checked={restoreSaved}
                    onChange={(e) => setRestoreSaved(e.target.checked)}
                  />
                  <span>
                    Replace the database with the copy saved from this version
                    ({fmtWhen(status.snapshot_taken_at)}). Leave this off to keep
                    current records and bring them forward.
                  </span>
                </label>
              )}
              <p className="text-amber-800 bg-amber-50 border border-amber-200 rounded p-2 text-xs">
                {status?.relation === 'older' || restoreSaved
                  ? 'Other users are paused once you continue, until the Windows permission prompt is answered. Make sure no one is mid-entry (billing, admissions).'
                  : 'Make sure no one is mid-entry (billing, admissions). The database is copied before the update. Approve the Windows permission prompt to continue.'}
              </p>
              <div className="flex justify-end gap-2 pt-1">
                <Button variant="outline" onClick={() => setConfirmOpen(false)}>Cancel</Button>
                <Button onClick={applyUpdate}>
                  {status?.relation === 'older'
                    ? <Undo2 className="h-4 w-4 mr-1" />
                    : <Rocket className="h-4 w-4 mr-1" />}
                  {status?.relation === 'older' ? 'Roll back & Restart' : 'Install & Restart'}
                </Button>
              </div>
            </CardContent>
          </Card>
        </div>
      )}

      {/* Offline update */}
      <Card>
        <CardHeader>
          <CardTitle className="flex items-center gap-2 text-base">
            <Upload className="h-5 w-5 text-gray-600" /> Offline update
          </CardTitle>
        </CardHeader>
        <CardContent className="space-y-3">
          <p className="text-xs text-gray-500">
            No internet on this machine? Get the installer and its
            <span className="font-mono"> manifest.json</span> from {brand.publisher},
            then upload both here. They are signature-verified before install.
            An older installer is accepted only when a database copy from that
            version is already saved.
          </p>
          <div className="grid sm:grid-cols-2 gap-3">
            <div>
              <label className="text-xs font-medium">Installer (.exe)</label>
              <input ref={installerRef} type="file" accept=".exe"
                     onChange={(e) => setOffInstaller(e.target.files?.[0] || null)}
                     className="block w-full text-xs mt-1" />
            </div>
            <div>
              <label className="text-xs font-medium">Manifest (manifest.json)</label>
              <input ref={manifestRef} type="file" accept=".json,application/json"
                     onChange={(e) => setOffManifest(e.target.files?.[0] || null)}
                     className="block w-full text-xs mt-1" />
            </div>
          </div>
          <Button variant="outline" size="sm" onClick={submitOffline}
                  disabled={offBusy || !offInstaller || !offManifest}>
            {offBusy ? <Loader2 className="h-4 w-4 mr-1 animate-spin" />
                     : <Upload className="h-4 w-4 mr-1" />}
            Verify &amp; stage update
          </Button>
        </CardContent>
      </Card>

      {/* Shut down server */}
      <Card className="border-red-200">
        <CardHeader>
          <CardTitle className="flex items-center gap-2 text-base">
            <PowerOff className="h-5 w-5 text-red-600" /> Shut down server
          </CardTitle>
        </CardHeader>
        <CardContent className="space-y-3">
          <p className="text-xs text-gray-500">
            Stops the {brand.displayName} server. Everyone on the network loses
            access until it is started again from the desktop or Start Menu
            icon on the server computer.
          </p>
          <Button variant="destructive" size="sm" onClick={() => setShutdownConfirm(true)}>
            <PowerOff className="h-4 w-4 mr-1" /> Shut Down Server
          </Button>
        </CardContent>
      </Card>

      {/* Shutdown confirm dialog (inline) */}
      {shutdownConfirm && (
        <div className="fixed inset-0 bg-black/40 flex items-center justify-center z-50">
          <Card className="max-w-md mx-4">
            <CardHeader>
              <CardTitle className="text-base">Shut down the server?</CardTitle>
            </CardHeader>
            <CardContent className="space-y-3 text-sm">
              <p>
                This stops the server for <strong>everyone</strong> on the
                network. The app must be restarted from the desktop or Start
                Menu icon on the server computer.
              </p>
              <p className="text-amber-800 bg-amber-50 border border-amber-200 rounded p-2 text-xs">
                Make sure no one is mid-entry (billing, admissions) before
                continuing.
              </p>
              <div className="flex justify-end gap-2 pt-1">
                <Button variant="outline" onClick={() => setShutdownConfirm(false)}>Cancel</Button>
                <Button variant="destructive" onClick={shutdownServer}>
                  <PowerOff className="h-4 w-4 mr-1" /> Shut Down
                </Button>
              </div>
            </CardContent>
          </Card>
        </div>
      )}
    </div>
  );
};

export default SoftwareUpdate;
