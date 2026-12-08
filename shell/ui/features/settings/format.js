// Numbers as Settings shows them, in the page's locale: sizes in decimal units (the core counts
// a gigabyte as 1,000,000,000 bytes, storage_service.py GB), and whole percentages.

const UNITS = [[1e12, 'TB'], [1e9, 'GB'], [1e6, 'MB'], [1e3, 'KB']];

export function bytes(value, locale) {
  const count = Math.max(0, Number(value) || 0);
  const [size, unit] = UNITS.find(([at]) => count >= at) ?? [1, 'B'];
  const amount = count / size;
  const digits = unit === 'B' || amount >= 10 ? 0 : 1;
  return `${new Intl.NumberFormat(locale, { maximumFractionDigits: digits }).format(amount)} ${unit}`;
}

export function percent(done, total, locale) {
  const share = total > 0 ? Math.min(1, Math.max(0, done / total)) : 0;
  return new Intl.NumberFormat(locale, { style: 'percent', maximumFractionDigits: 0 }).format(Math.floor(share * 100) / 100);
}

export const count = (value, locale) => new Intl.NumberFormat(locale).format(Number(value) || 0);
