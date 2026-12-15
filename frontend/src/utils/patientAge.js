/** Shared patient age helpers — mirrors backend/app/utils/patient_age.py */

const toInt = (v) => {
  if (v === '' || v == null) return null;
  const n = parseInt(v, 10);
  return Number.isNaN(n) ? null : n;
};

const plural = (n, unit) => `${n} ${unit}${n === 1 ? '' : 's'}`;

export function computeAgeFromDob(dobStr) {
  if (!dobStr) return { years: '', months: '', days: '' };
  const today = new Date();
  today.setHours(0, 0, 0, 0);
  const birth = new Date(`${dobStr}T00:00:00`);
  if (Number.isNaN(birth.getTime())) return { years: '', months: '', days: '' };
  let totalMonths = (today.getFullYear() - birth.getFullYear()) * 12
    + (today.getMonth() - birth.getMonth());
  if (today.getDate() < birth.getDate()) totalMonths -= 1;
  if (totalMonths < 0) totalMonths = 0;

  // Days since the last whole-month anniversary (clamped to month length).
  const annYear = birth.getFullYear() + Math.floor((birth.getMonth() + totalMonths) / 12);
  const annMonth = (birth.getMonth() + totalMonths) % 12;
  const lastDay = new Date(annYear, annMonth + 1, 0).getDate();
  const anniversary = new Date(annYear, annMonth, Math.min(birth.getDate(), lastDay));
  const days = Math.max(0, Math.round((today - anniversary) / 86400000));

  return {
    years: String(Math.floor(totalMonths / 12)),
    months: String(totalMonths % 12),
    days: String(days),
  };
}

/** Days are shown only for infants (< 24 months); dropped for older patients. */
export function formatAgeParts({ years, months, totalMonths, days } = {}) {
  const d = Number(days) || 0;
  if (totalMonths == null) {
    const y = Number(years) || 0;
    const m = Number(months) || 0;
    if (years == null && months == null && !d) return '';
    totalMonths = y * 12 + m;
  }
  if (totalMonths <= 0) return d > 0 ? plural(d, 'Day') : '';
  if (totalMonths < 24) {
    return d > 0 ? `${plural(totalMonths, 'Month')} ${plural(d, 'Day')}` : plural(totalMonths, 'Month');
  }
  const y = Math.floor(totalMonths / 12);
  const m = totalMonths % 12;
  if (m === 0) return plural(y, 'Year');
  return `${plural(y, 'Year')} ${plural(m, 'Month')}`;
}

export function formatPatientAge(patient) {
  if (!patient) return '';
  if (patient.date_of_birth) {
    return formatAgeParts(computeAgeFromDob(patient.date_of_birth));
  }
  if (patient.age != null || patient.age_months != null || patient.age_days != null) {
    return formatAgeParts({
      years: patient.age ?? 0,
      months: patient.age_months ?? 0,
      days: patient.age_days ?? 0,
    });
  }
  return '';
}

export function hasValidAge(form) {
  if (form.date_of_birth) return true;
  return [form.age, form.age_months, form.age_days].some((v) => {
    const n = toInt(v);
    return n != null && n > 0;
  });
}

export function applyDobToForm(form, dob) {
  const updates = { date_of_birth: dob };
  if (dob) {
    const { years, months, days } = computeAgeFromDob(dob);
    updates.age = years;
    updates.age_months = months;
    updates.age_days = days;
  }
  return { ...form, ...updates };
}

export function parseAgeFields(form) {
  return {
    age: toInt(form.age),
    age_months: toInt(form.age_months),
    age_days: toInt(form.age_days),
  };
}
