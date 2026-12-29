import { temperatureError } from './bodyTemperature';

/** Readings outside these are typing mistakes. Same limits as the server (app/utils/vital_limits.py). */
export const VITAL_LIMITS = {
  bp_systolic: { min: 40, max: 300 },
  bp_diastolic: { min: 20, max: 200 },
  heart_rate: { min: 20, max: 300 },
  respiratory_rate: { min: 4, max: 80 },
  spo2: { min: 40, max: 100 },
  blood_glucose: { min: 10, max: 1000 },
  pain: { min: 0, max: 10 },
  gcs: { min: 3, max: 15 },
  weight: { min: 0.5, max: 500 },
  height: { min: 20, max: 250 },
};

export function limitError(value, { min, max }) {
  if (value === '' || value === null || value === undefined) return '';
  const n = Number(value);
  return n >= min && n <= max ? '' : `Must be between ${min} and ${max}`;
}

/** Why an outpatient vital_signs payload can't be saved, or ''. */
export function vitalSignsError(data) {
  const [systolic, diastolic] = (data.blood_pressure || '').split('/');
  const checks = [
    ['BP systolic', systolic, 'bp_systolic'],
    ['BP diastolic', diastolic, 'bp_diastolic'],
    ['Heart rate', data.heart_rate, 'heart_rate'],
    ['Respiratory rate', data.respiratory_rate, 'respiratory_rate'],
    ['SpO₂', data.oxygen_saturation, 'spo2'],
    ['Pain scale', data.pain_scale, 'pain'],
    ['Weight', data.weight, 'weight'],
    ['Height', data.height, 'height'],
  ];
  for (const [label, value, key] of checks) {
    const error = limitError(value, VITAL_LIMITS[key]);
    if (error) return `${label}: ${error.charAt(0).toLowerCase()}${error.slice(1)}`;
  }
  return temperatureError(data.temperature);
}
