import React, { useEffect, useState } from 'react';
import axios from 'axios';
import { Input } from '../ui/input';
import { Select, SelectContent, SelectItem, SelectTrigger, SelectValue } from '../ui/select';

export const DEFAULT_ACCOUNT_GROUP = 'Sundry Creditors';
const NEW_GROUP = '__new_group__';

/** Pick a supplier account group, or type a new one. */
export default function SupplierAccountGroupSelect({ value, onChange }) {
  const [groups, setGroups] = useState([DEFAULT_ACCOUNT_GROUP]);
  const [typing, setTyping] = useState(false);

  useEffect(() => {
    let cancelled = false;
    axios.get('/api/pharmacy/suppliers/account-groups')
      .then((r) => {
        if (!cancelled && Array.isArray(r.data) && r.data.length) setGroups(r.data.map((g) => g.name));
      })
      .catch(() => { /* the default group and typing a name still work */ });
    return () => { cancelled = true; };
  }, []);

  if (typing) {
    return (
      <div>
        <Input
          autoFocus
          maxLength={60}
          placeholder="New group name"
          value={value || ''}
          onChange={(e) => onChange(e.target.value)}
        />
        <button
          type="button"
          className="text-xs text-blue-600 hover:underline mt-1"
          onClick={() => { setTyping(false); onChange(DEFAULT_ACCOUNT_GROUP); }}
        >
          Choose from list
        </button>
      </div>
    );
  }

  const current = value || DEFAULT_ACCOUNT_GROUP;
  const listed = groups.find((g) => g.toLowerCase() === current.toLowerCase());
  const options = listed ? groups : [...groups, current];

  return (
    <Select
      value={listed || current}
      onValueChange={(v) => {
        if (v === NEW_GROUP) {
          setTyping(true);
          onChange('');
        } else {
          onChange(v);
        }
      }}
    >
      <SelectTrigger className="h-9"><SelectValue /></SelectTrigger>
      <SelectContent>
        {options.map((g) => <SelectItem key={g} value={g}>{g}</SelectItem>)}
        <SelectItem value={NEW_GROUP}>+ New group…</SelectItem>
      </SelectContent>
    </Select>
  );
}
