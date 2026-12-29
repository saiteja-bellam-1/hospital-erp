import React, { useState } from 'react';
import { Label } from '../ui/label';
import VitalNumberInput from './VitalNumberInput';
import { celsiusToF, looksLikeCelsius, temperatureError } from '../../utils/bodyTemperature';

/** °F body temperature; offers to convert a reading that was typed in °C. */
export default function TemperatureInput({ value, onChange, id = 'body-temperature' }) {
  const [editing, setEditing] = useState(false);
  const error = temperatureError(value);
  const celsius = looksLikeCelsius(value);
  const show = Boolean(error) && !editing;
  return (
    <div>
      <Label htmlFor={id}>Temperature (°F)</Label>
      <VitalNumberInput
        id={id}
        decimals={1}
        placeholder="98.6"
        value={value}
        aria-invalid={show}
        className={show ? 'border-red-500' : ''}
        onFocus={() => setEditing(true)}
        onBlur={() => setEditing(false)}
        onChange={(e) => onChange(e.target.value)}
      />
      {show && (
        <p className="mt-1 text-xs text-red-600" role="alert">
          {celsius ? `${value} looks like °C. ` : error}
          {celsius && (
            <button type="button" className="font-medium underline" onClick={() => onChange(String(celsiusToF(value)))}>
              Use {celsiusToF(value)} °F
            </button>
          )}
        </p>
      )}
    </div>
  );
}
