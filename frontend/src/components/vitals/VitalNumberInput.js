import React, { useEffect, useRef, useState } from 'react';
import { Input } from '../ui/input';
import { limitError } from '../../utils/vitalLimits';

/**
 * Number box for clinical readings. Not type="number": there the arrow keys
 * change the reading, and "98e" shows on screen while the form sees a blank.
 * Here only a plain number can be typed. Whole-number fields still take one
 * decimal and round it on leaving: swallowing the dot would turn 72.5 into 725.
 */
export default function VitalNumberInput({ value, onChange, onFocus, onBlur, decimals = 0, min, max, className = '', ...props }) {
  const ref = useRef(null);
  const allowed = new RegExp(`^\\d{0,4}(\\.\\d{0,${decimals || 1}})?$`);
  const text = value === null || value === undefined ? '' : String(value);

  const [editing, setEditing] = useState(false);
  const error = min === undefined ? '' : limitError(text, { min, max });
  const show = Boolean(error) && !editing;

  // Stops the surrounding form from submitting, where there is one.
  useEffect(() => { ref.current?.setCustomValidity(error); }, [error]);

  return (
    <>
    <Input
      aria-invalid={show}
      {...props}
      className={`${className} ${show ? 'border-red-500' : ''}`}
      onFocus={(e) => { setEditing(true); onFocus?.(e); }}
      ref={ref}
      type="text"
      inputMode={decimals ? 'decimal' : 'numeric'}
      autoComplete="off"
      value={text}
      onChange={(e) => {
        const next = e.target.value.trim().replace(',', '.');
        if (allowed.test(next)) onChange({ target: { value: next } });
      }}
      onBlur={(e) => {
        setEditing(false);
        // "98." and "." are half-typed; keep only the number.
        let settled = text.replace(/\.$/, '');
        if (!decimals && settled.includes('.')) settled = String(Math.round(Number(settled)));
        if (settled !== text) onChange({ target: { value: settled } });
        onBlur?.(e);
      }}
    />
    {show && <p className="mt-1 text-xs text-red-600" role="alert">{error}</p>}
    </>
  );
}
