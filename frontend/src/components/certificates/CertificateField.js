import React from 'react';
import { Plus, Trash2 } from 'lucide-react';
import { Button } from '../ui/button';
import { Input } from '../ui/input';
import { Label } from '../ui/label';
import { Textarea } from '../ui/textarea';

const INPUT_TYPES = { date: 'date', datetime: 'datetime-local', time: 'time' };

function Choices({ field, value, onChange, multiple }) {
  const chosen = multiple ? value || [] : [value].filter(Boolean);
  const toggle = (option) => {
    const on = chosen.includes(option);
    if (multiple) onChange(on ? chosen.filter((o) => o !== option) : [...chosen, option]);
    else onChange(on ? '' : option);
  };
  return (
    <div role="group" aria-label={field.label} className="mt-1 flex flex-wrap gap-2">
      {field.options.map((option) => (
        <Button key={option} type="button" size="sm" aria-pressed={chosen.includes(option)}
          variant={chosen.includes(option) ? 'default' : 'outline'} onClick={() => toggle(option)}>
          {option}
        </Button>
      ))}
    </div>
  );
}

function Rows({ field, value, onChange }) {
  const rows = value || [];
  const edit = (index, key, text) => onChange(rows.map((r, i) => (i === index ? { ...r, [key]: text } : r)));
  return (
    <div className="mt-1 space-y-2">
      {rows.map((row, index) => (
        // eslint-disable-next-line react/no-array-index-key
        <div key={index} className="flex gap-2">
          {field.columns.map((c) => (
            <Input key={c.key} className="h-9 min-w-0" placeholder={c.label} aria-label={`${c.label}, row ${index + 1}`}
              maxLength={300} value={row[c.key] || ''} onChange={(e) => edit(index, c.key, e.target.value)} />
          ))}
          <Button type="button" variant="ghost" size="sm" className="h-9 w-9 shrink-0 p-0"
            aria-label={`Remove row ${index + 1}`} onClick={() => onChange(rows.filter((_, i) => i !== index))}>
            <Trash2 className="h-4 w-4" />
          </Button>
        </div>
      ))}
      <Button type="button" variant="outline" size="sm" disabled={rows.length >= 30}
        onClick={() => onChange([...rows, {}])}>
        <Plus className="mr-1 h-4 w-4" /> Add row
      </Button>
    </div>
  );
}

/** One input of a certificate, drawn from its definition in certificate_catalog.py. */
export default function CertificateField({ field, value, onChange }) {
  const id = `cert_${field.key}`;
  const choice = ['select', 'yesno', 'checks'].includes(field.type);
  const wide = ['textarea', 'rows', 'checks'].includes(field.type);
  let control;
  if (choice) {
    control = <Choices field={field} value={value} onChange={onChange} multiple={field.type === 'checks'} />;
  } else if (field.type === 'rows') {
    control = <Rows field={field} value={value} onChange={onChange} />;
  } else if (field.type === 'textarea') {
    control = (
      <Textarea id={id} rows={field.key === 'content' ? 10 : 2} className="mt-1" maxLength={4000}
        value={value || ''} onChange={(e) => onChange(e.target.value)} />
    );
  } else {
    control = (
      <Input id={id} type={INPUT_TYPES[field.type] || 'text'} className="mt-1 h-9" maxLength={300}
        value={value || ''} onChange={(e) => onChange(e.target.value)} />
    );
  }
  return (
    <div className={wide ? 'sm:col-span-2' : undefined}>
      {choice || field.type === 'rows'
        ? <p className="text-sm font-medium leading-none">{field.label}</p>
        : <Label htmlFor={id}>{field.label}</Label>}
      {control}
      {field.help && <p className="mt-1 text-xs text-gray-500">{field.help}</p>}
    </div>
  );
}
