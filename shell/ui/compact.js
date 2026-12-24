import { createThemeController } from './theme.js';
import { brandMark } from './brand.js';
import { en, es } from './compact-resources.js';

const root = document.querySelector('#compact');
const core = window.__TAURI__?.core;
const listen = window.__TAURI__?.event?.listen;
let themeController = null;
let snapshot = null, lang = 'en', strings = en, error = '', actionError = '', busy = false, timer = null, recordingAt = 0;
const t = key => String(strings[key] ?? en[key] ?? key);
const esc = value => String(value ?? '').replace(/[&<>"']/g, c => ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
const fmt = value => { const n = Math.max(0, Math.round(Number(value) || 0)); return Math.floor(n / 60) + ':' + String(n % 60).padStart(2, '0'); };
const validNumber = value => typeof value === 'number' && Number.isFinite(value) && value >= 0;
const isRecording = () => ['recording','paused'].includes(snapshot?.state);
function presence(value) {
  if (['connected','standby'].includes(value)) return t('connected');
  if (value === 'capturing') return t('recording');
  if (['connecting','recovery'].includes(value)) return t('connecting');
  if (['out_of_range','disconnected','away'].includes(value)) return t('away');
  if (['available','in_range','ready'].includes(value)) return t('available');
  return String(value || '').includes('fault') ? t('attention') : t('unknown');
}
function captureGate() {
  if (!snapshot || error) return t('coreUnavailable');
  if (isRecording()) return '';
  const settings = snapshot.settings || {};
  if (!settings.consent_accepted) return t('recordingNeedsConsent');
  if (!settings.onboarding_complete) return t('setupNeeded');
  if (['scanning','connecting','confirming','not_confirmed'].includes(snapshot.device?.pairing?.phase)) return t('pairingBusy');
  if (settings.source === 'omi' && !snapshot.device?.claimed) return t('pairNeeded');
  return '';
}
function eventData(event) { const raw = event?.payload ?? event; return {name:raw?.event || raw?.kind || event?.event,payload:raw?.payload ?? raw?.data ?? raw}; }
function invoke(method, params = null) { if (!core?.invoke) return Promise.reject(Error(t('noBridge'))); return core.invoke('rpc', {method, params}); }
function native(command, params) { if (!core?.invoke) return Promise.reject(Error(t('noBridge'))); return core.invoke(command, params); }
async function commandResult(kind, payload = null) {
  const queued = await invoke('command', {kind, payload});
  const id = queued?.command_id;
  if (!Number.isInteger(id)) throw Error(t('commandFailed'));
  const deadline = Date.now() + 30000;
  while (Date.now() < deadline) {
    const row = await invoke('command.result', {id});
    if (row?.done_at) {
      if (!/^ok(?::|$)/i.test(String(row.result || ''))) throw Error(t('commandFailed'));
      return row;
    }
    await new Promise(resolve => setTimeout(resolve, 500));
  }
  throw Error(t('commandPending'));
}
function elapsed() { const duration = Number(snapshot?.session?.duration_s) || 0; if (snapshot?.state !== 'recording') return duration; const started = Date.parse(snapshot?.session?.capture_started_at || '') || recordingAt; return duration + (started ? Math.max(0, (Date.now() - started) / 1000) : 0); }
function applyStatus(value) {
  snapshot = value;
  themeController?.setPreference(snapshot?.settings?.appearance);
  lang = snapshot?.settings?.language === 'es' ? 'es' : 'en';
  strings = lang === 'es' ? es : en;
  document.documentElement.lang = lang;
  error = '';
}
function render() {
  const d = snapshot?.device || {}, settings = snapshot?.settings || {}, paired = !!d.claimed && !error;
  const gate = captureGate(), state = snapshot?.state || 'idle', name = d.name || d.nickname || d.advertised_name || t('omi');
  const batteryKnown = paired && validNumber(d.battery), stale = batteryKnown && !!d.battery_stale;
  const stamp = d.battery_updated_at && !Number.isNaN(Date.parse(d.battery_updated_at)) ? new Date(d.battery_updated_at).toLocaleString(lang === 'es' ? 'es-MX' : 'en-US') : '';
  const batteryTitle = stale ? t('lastReading') + (stamp ? ': ' + stamp : '') : t('battery');
  const status = error ? t('coreUnavailable') : paired ? presence(d.presence) : t('notPaired');
  const stateLabel = busy ? t('working') : state === 'recording' ? t('recording') : state === 'paused' ? t('paused') : state === 'transcribing' ? t('working') : t('ready');
  const problem = actionError || (!error && snapshot?.mic_stopped ? t('micStopped') : '');
  root.innerHTML = '<div class="compact"><header class="compact-header">' + brandMark('brand-mark') + '<span class="brand-word">' + esc(t('appName')) + '</span><span class="brand-tagline">' + esc(t('tagline')) + '</span></header>' +
    '<section class="device-card" title="' + esc(name) + '"><div class="device-line"><strong class="device-name">' + esc(name) + '</strong><span class="device-status ' + (paired && ['connected','standby','capturing'].includes(d.presence) ? 'good' : '') + '">' + esc(status) + '</span></div><div class="device-meta"><span class="' + (stale ? 'stale' : '') + '" title="' + esc(batteryTitle) + '">' + esc(t('battery')) + ' ' + (batteryKnown ? Math.round(d.battery) + '%' : '—') + '</span><span>' + esc(t('local')) + '</span></div></section>' +
    '<section class="main"><div class="source-switch" role="group" aria-label="'+esc(t('source'))+'">'+['mic','omi'].map(source=>'<button data-action="source" data-source="'+source+'" aria-pressed="'+(settings.source===source)+'" '+(busy||isRecording()||error?'disabled':'')+'>'+esc(t(source))+'</button>').join('')+'</div>' + (error || gate ? '<p class="notice">' + esc(error || gate) + '</p>' + (error ? '<button class="secondary" data-action="retry">' + esc(t('retry')) + '</button>' : '') : '<span class="source-label">' + esc(settings.source === 'omi' ? t('omi') : t('mic')) + '</span><button class="record ' + (isRecording() ? 'live' : '') + '" data-action="record" ' + (busy ? 'disabled' : '') + ' aria-label="' + esc(busy ? t('working') : isRecording() ? t('stop') : t('start')) + '">' + brandMark('record-mark') + '</button><strong class="state">' + esc(stateLabel) + '</strong><span class="timer">' + fmt(elapsed()) + '</span><p class="hint">' + esc(isRecording() ? t('stopHint') : t('tapHint')) + '</p>') +
    (problem ? '<p class="action-error" role="alert">' + esc(problem) + '</p>' : '') + '</section>' +
    '<div class="queue"><span>' + esc(t('queue')) + '</span><strong>' + (error ? '—' : String((snapshot?.queue || []).length)) + ' ' + esc((snapshot?.queue || []).length === 1 ? t('file') : t('files')) + '</strong></div><footer class="footer"><button class="open-main" data-action="open">' + esc(t('openMain')) + '</button><button class="secondary" data-action="hide" aria-label="' + esc(t('hide')) + '" title="' + esc(t('hide')) + '">×</button></footer></div>';
  clearInterval(timer);
  timer = isRecording() ? setInterval(() => { const node = root.querySelector('.timer'); if (node) node.textContent = fmt(elapsed()); }, 1000) : null;
}
async function refresh() { try { applyStatus(await invoke('status')); } catch { error = t('coreUnavailable'); } render(); }
async function record() {
  if (busy) return;
  const gate = captureGate();
  if (gate) { actionError = gate; render(); return; }
  busy = true; actionError = ''; render();
  try {
    if (isRecording()) { await commandResult('stop_capture'); await commandResult('end_session'); }
    else { await commandResult('start_capture', {source:snapshot.settings.source || 'mic'}); recordingAt = Date.now(); }
    await refresh();
  } catch (err) { actionError = String(err?.message || t('commandFailed')); }
  finally { busy = false; render(); }
}
document.addEventListener('click', async event => {
  const element = event.target.closest('[data-action]');
  const action = element?.dataset.action;
  try {
    if (action === 'source' && !busy && !isRecording() && !error) {
      if (!['mic','omi'].includes(element.dataset.source)) return;
      busy=true; render();
      try { await invoke('settings.set', {values:{source:element.dataset.source}}); await refresh(); }
      finally { busy=false; render(); }
    }
    else if (action === 'record') await record();
    else if (action === 'open') await native('show_main_window');
    else if (action === 'hide') await native('hide_compact_window');
    else if (action === 'retry') await refresh();
  } catch { actionError = t('commandFailed'); render(); }
});
document.addEventListener('keydown', event => { if (event.key === 'Escape') native('hide_compact_window').catch(() => {}); });
async function start() {
  themeController = createThemeController();
  if (listen) {
    try {
      await listen('core-event', event => {
        const data = eventData(event);
        if (data.name === 'status' || (data.payload?.state && data.payload?.settings)) { applyStatus(data.payload); render(); }
        else if (data.name === 'claim_progress' && snapshot) { snapshot.device = {...snapshot.device, pairing:data.payload}; render(); }
      });
      await listen('core-error', () => { error = t('coreUnavailable'); render(); });
    } catch { error = t('coreUnavailable'); }
  }
  await refresh();
}
start();
