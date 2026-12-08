// The pendant's state in plain words: what the core's `status` says about the pendant
// (app_service.py `_snapshot`), read as 0.2.10 read it (app.js `presenceText`, `reading`,
// `when`). Each function takes the feature's translator `t` and returns text; none touches
// the page.

const VALID = value => typeof value === 'number' && Number.isFinite(value) && value >= 0;

// A time the core reports, in the app's language; the words for unknown when it is missing.
export function when(t, locale, value) {
  const date = new Date(value ?? '');
  if (!value || Number.isNaN(date.valueOf())) return t('unknown');
  return date.toLocaleString(locale, { month: 'short', day: 'numeric', hour: 'numeric', minute: '2-digit' });
}

// The connection the pendant is in, as the card names it.
export function presence(t, device, coreStopped) {
  if (coreStopped) return t('unavailable');
  if (!device?.claimed) return t('notPaired');
  const value = String(device.presence ?? '');
  if (['connected', 'standby'].includes(value)) return t('connected');
  if (['available', 'in_range', 'ready'].includes(value)) return t('available');
  if (value === 'capturing') return t('recording');
  if (['connecting', 'recovery'].includes(value)) return t('connecting');
  if (['away', 'out_of_range', 'disconnected'].includes(value)) return t('away');
  if (value.includes('fault')) return t('needsAttention');
  return t('unknown');
}

export const isConnected = device => ['connected', 'standby', 'capturing'].includes(device?.presence);

// A battery or storage reading: its text, whether it is known, and whether it is stale (older
// than a minute, or the pendant is not connected: `_stale_metric`), with the words of its
// title: "Last reading: <when>" (W28).
export function reading(t, locale, value, stale, timestamp, format) {
  const known = VALID(value);
  const old = known && !!stale;
  const stamp = timestamp && !Number.isNaN(Date.parse(timestamp)) ? `${t('lastReading')}: ${when(t, locale, timestamp)}` : t('lastReading');
  return { known, text: known ? format(value) : '—', stale: old, title: old ? stamp : '' };
}

export const percent = value => `${Math.round(value)}%`;

// "2 recordings waiting on the pendant": the files it stores, which a pull takes off it.
export function waiting(t, files) {
  if (!Number.isInteger(files) || files < 0) return t('waitingUnknown');
  if (files === 0) return t('waitingNone');
  return files === 1 ? t('waitingOne') : t('waitingMany', { count: files });
}

// When a pull last finished (`empty.paired.last_import_at`, the core's last good drain).
export function lastPull(t, locale, at) {
  return at ? t('lastPull', { when: when(t, locale, at) }) : t('lastPullNever');
}

// The pendant's name: the nickname, else the name it advertises, else "Omi".
export const pendantName = (t, device) => device?.name || device?.nickname || device?.advertised_name || t('omi');
