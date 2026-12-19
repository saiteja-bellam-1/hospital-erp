import React, { useCallback, useEffect, useState } from 'react';
import axios from 'axios';
import { HeartPulse, Loader2 } from 'lucide-react';
import { Badge } from '../ui/badge';
import { Card, CardContent } from '../ui/card';
import { useAdminRecordOverride } from './AdminRecordOverride';

/**
 * Hospital-wide Code Blue / RRT events (GET /api/inpatient/code-blue) with the
 * admin edit + delete overrides. Used in Inpatient → Quality Reports.
 */
const WINDOWS = [30, 90, 365];

const CodeBlueEventsList = () => {
  const [days, setDays] = useState(30);
  const [rows, setRows] = useState([]);
  const [stats, setStats] = useState(null);
  const [loading, setLoading] = useState(false);
  const [error, setError] = useState(false);

  const load = useCallback(async () => {
    setLoading(true);
    setError(false);
    try {
      const [list, rep] = await Promise.all([
        axios.get('/api/inpatient/code-blue', { params: { days } }),
        axios.get('/api/inpatient/reports/code-blue', { params: { days } }).catch(() => null),
      ]);
      setRows(Array.isArray(list.data) ? list.data : []);
      setStats(rep?.data || null);
    } catch {
      setError(true);
      setRows([]);
    } finally {
      setLoading(false);
    }
  }, [days]);

  useEffect(() => { load(); }, [load]);

  const adminOv = useAdminRecordOverride(() => load());

  return (
    <div>
      <div className="flex items-center justify-between gap-2 mb-2 flex-wrap">
        <h3 className="text-md font-semibold flex items-center gap-1.5">
          <HeartPulse className="h-4 w-4" /> Code Blue / RRT Events ({rows.length})
          {loading && <Loader2 className="h-3.5 w-3.5 animate-spin text-gray-400" />}
        </h3>
        <div className="flex items-center gap-2 text-xs">
          {stats?.mean_response_time_seconds != null && (
            <span className="text-gray-600">Mean response {stats.mean_response_time_seconds}s</span>
          )}
          <select
            className="h-8 rounded-md border border-input bg-background px-2 text-xs"
            value={days}
            onChange={(e) => setDays(Number(e.target.value))}
          >
            {WINDOWS.map((d) => <option key={d} value={d}>Last {d} days</option>)}
          </select>
        </div>
      </div>
      {error ? (
        <Card><CardContent className="py-6 text-center text-sm text-red-600">Could not load Code Blue events.</CardContent></Card>
      ) : rows.length === 0 ? (
        <Card><CardContent className="py-6 text-center text-sm text-gray-500">No Code Blue or RRT events in this window.</CardContent></Card>
      ) : (
        <div className="border rounded overflow-x-auto">
          <table className="w-full text-sm">
            <thead className="bg-gray-50"><tr>
              <th className="px-3 py-2 text-left">When</th>
              <th className="px-3 py-2 text-left">Type</th>
              <th className="px-3 py-2 text-left">Patient</th>
              <th className="px-3 py-2 text-left">Location</th>
              <th className="px-3 py-2 text-right">Response</th>
              <th className="px-3 py-2 text-left">Outcome</th>
              <th className="px-3 py-2 text-left">Activated by</th>
              <th className="px-3 py-2" />
            </tr></thead>
            <tbody>
              {rows.map((c) => (
                <tr key={c.id} className="border-t align-top">
                  <td className="px-3 py-2 text-xs whitespace-nowrap">{c.event_datetime ? new Date(c.event_datetime).toLocaleString() : '—'}</td>
                  <td className="px-3 py-2 text-xs">{c.event_type === 'rrt' ? 'RRT' : 'Code Blue'}</td>
                  <td className="px-3 py-2">{c.patient_name || '—'}</td>
                  <td className="px-3 py-2 text-xs">{c.location}</td>
                  <td className="px-3 py-2 text-right text-xs">{c.response_time_seconds != null ? `${c.response_time_seconds}s` : '—'}</td>
                  <td className="px-3 py-2"><Badge variant="outline" className="text-xs capitalize">{(c.outcome || '').replace(/_/g, ' ')}</Badge></td>
                  <td className="px-3 py-2 text-xs">{c.activated_by_name || '—'}</td>
                  <td className="px-3 py-2 text-right">{adminOv.actions('code-blue', c)}</td>
                </tr>
              ))}
            </tbody>
          </table>
        </div>
      )}
      {adminOv.dialog}
    </div>
  );
};

export default CodeBlueEventsList;
