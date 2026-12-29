/** Body temperature: staff read and type °F everywhere; inpatient vitals are stored in °C. */
const MIN_C = 25;
const MAX_C = 45;
export const MIN_F = 77;
export const MAX_F = 113;

const isBlank = (v) => v === '' || v === null || v === undefined;

export const celsiusToF = (c) => Math.round((Number(c) * 9 / 5 + 32) * 10) / 10;

/** Two decimals, so the °F reading comes back exactly as typed. */
export const fahrenheitToC = (f) => Math.round((Number(f) - 32) * 5 / 9 * 100) / 100;

/** A °F number that was typed into the old °C box; nothing above 45 can be °C. */
export const isMisfiledFahrenheit = (c) => !isBlank(c) && Number(c) > MAX_C;

/**
 * Stored inpatient °C as °F, or null. Misfiled °F rows show as they were typed.
 */
export function storedTempToF(c) {
  if (isBlank(c)) return null;
  return isMisfiledFahrenheit(c) ? Number(c) : celsiusToF(c);
}

export const looksLikeCelsius = (v) => !isBlank(v) && Number(v) >= MIN_C && Number(v) <= MAX_C;

/** Why a typed °F reading can't be saved, or '' when it is fine or blank. */
export function temperatureError(v) {
  if (isBlank(v)) return '';
  const n = Number(v);
  if (n >= MIN_F && n <= MAX_F) return '';
  if (looksLikeCelsius(v)) return `${v} looks like °C. Enter the temperature in °F.`;
  return `Temperature must be between ${MIN_F} and ${MAX_F} °F.`;
}
