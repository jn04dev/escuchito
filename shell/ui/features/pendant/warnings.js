// The core's pendant warnings that 0.2.10 raised and never showed (warning rows W1 to W9;
// PD-9, ruled on 2026-11-20 as option 3: in the app only, no OS notification). They
// arrive as the `event` push (pipeline/storage_guard.py: `device_storage_pressure` on each
// tier change and hourly from high up, `device_storage_health`, `device_storage_staleness`;
// capture/device_sync/pipeline.py: `stranded_pull`). At the lower tiers a banner shows at the
// sidebar's foot, beside the pendant it is about, until the state clears or it is dismissed;
// at critical, emergency and wedged a dialog opens and the main window comes to the front,
// since Escuchito mostly runs with its window closed (the plan's recommendation, taken with
// option 3), again at each reminder. The words are the core's own, in the app's language, under
// a title of ours, with a line naming which limit is near, files or bytes (lesson L15).
//
// The core does not put these states in `status` (T0-2's fields were never added), so a
// warning raised before this window listened shows only at its next event.
//
// The offer to continue a recording with the built-in mic when the pendant's link dies (W11)
// is 0.2.10's dialog (`failover_offer`): Continue with mic or End session, each sent as its
// command; it closes by itself when the core's grace has passed.
import { createRedraw } from './redraw.js';

// The guard's thresholds (storage_guard.py DEFAULT_FILE_THRESHOLDS, DEFAULT_BYTE_THRESHOLDS, the
// wedged limits of GuardConfig): files 20/30/40/46, bytes 50/70/85/95 %, both 99 when wedged.
const FILES = Object.freeze({ elevated: 20, high: 30, critical: 40, emergency: 46, wedged: 99 });
const BYTES = Object.freeze({ elevated: 50, high: 70, critical: 85, emergency: 95, wedged: 99 });
const BANNER = new Set(['elevated', 'high']);
const DIALOG = new Set(['critical', 'emergency', 'wedged']);

const TITLE = {
  elevated: t => t('pressureElevated'), high: t => t('pressureHigh'), critical: t => t('pressureCritical'),
  emergency: t => t('pressureEmergency'), wedged: t => t('pressureWedged'),
};

const words = (pendant, table) => (table && (table[pendant.language()] ?? table.en)) || '';

// "21 recordings on the pendant: the count is near its limit", for each limit that is reached.
function limits(t, payload) {
  const tier = payload.to;
  const files = Number(payload.file_count);
  const fill = Number(payload.fill_percent);
  const near = [];
  if (Number.isFinite(files) && payload.file_count !== null && files >= FILES[tier]) near.push(t('limitFiles', { count: files }));
  if (Number.isFinite(fill) && payload.fill_percent !== null && fill >= BYTES[tier]) near.push(t('limitBytes', { percent: Math.round(fill) }));
  return near;
}

function staleTitle(t, hours) {
  const age = Number(hours) || 0;
  return age < 48 ? t('staleHours', { hours: Math.round(age) }) : t('staleDays', { days: Math.round(age / 24) });
}

export function mountWarnings(host, pendant) {
  const { app, t } = pendant;
  const { h } = app;
  const element = h('div', { class: 'pendant-warnings' });
  host.append(element);
  const redraw = createRedraw(element);
  const banners = new Map();
  let dialog = null;
  let offer = null;

  const front = () => app.rpc.native('show_main_window').catch(() => {});

  function openDialog(key, content) {
    // The same dialog still open (the window closed is only hidden): bring it forward again.
    if (dialog?.key === key && dialog.sheet.isOpen()) { front(); return; }
    dialog?.sheet.close('replaced');
    const sheet = app.sheet({
      title: content.title,
      body: ({ h: make, icon }) => [make('div', { class: 'pendant-alarm-icon' }, icon('warning')), ...[content.body, ...content.lines].filter(Boolean).map(line => make('p', {}, line))],
      actions: [{ id: 'understood', label: t('understood'), kind: 'primary' }],
    });
    sheet.element.classList.add('pendant-alarm');
    dialog = { key, sheet };
    front();
  }
  const closeDialog = () => { dialog?.sheet.close('cleared'); dialog = null; };

  function onPressure(payload) {
    const tier = payload?.to;
    if (!tier || !(BANNER.has(tier) || DIALOG.has(tier))) { banners.delete('pressure'); closeDialog(); return; }
    const content = {
      title: TITLE[tier](t), body: words(pendant, payload.guidance),
      lines: [...limits(t, payload), tier === 'wedged' || payload.terminal ? t('wedgedNotSynced') : ''].filter(Boolean),
    };
    banners.set('pressure', { ...content, tone: DIALOG.has(tier) ? 'danger' : 'warning' });
    if (DIALOG.has(tier)) openDialog(tier === 'wedged' ? 'wedged' : `pressure:${tier}`, content);
    else if (dialog && dialog.key !== 'wedged') closeDialog();
  }

  function onHealth(payload) {
    if (payload?.to === 'wedged') {
      const content = { title: TITLE.wedged(t), body: words(pendant, payload.guidance?.degraded) || words(pendant, payload.guidance), lines: [t('wedgedNotSynced')] };
      banners.set('health', { ...content, tone: 'danger' });
      openDialog('wedged', content);
    } else if (payload?.to === 'degraded') {
      banners.set('health', { title: t('healthDegraded'), body: words(pendant, payload.guidance?.degraded) || words(pendant, payload.guidance), lines: [], tone: 'warning' });
    } else {
      banners.delete('health');
    }
  }

  function onStaleness(payload) {
    const to = String(payload?.to ?? '');
    if (to !== 'notice' && !to.startsWith('escalating')) { banners.delete('stale'); return; }
    const projected = Number.isFinite(payload.projected_file_count) && Number.isFinite(payload.projected_fill_percent)
      ? t('staleProjection', { count: payload.projected_file_count, percent: Math.round(payload.projected_fill_percent) }) : '';
    banners.set('stale', { title: staleTitle(t, payload.age_hours), body: words(pendant, payload.guidance), lines: [projected].filter(Boolean), tone: 'warning' });
  }

  function onOffer(payload) {
    offer?.sheet.close('replaced');
    const id = payload?.dead_segment_id;
    let timer = null;
    const answered = kind => app.call('command', { kind, payload: { dead_segment_id: id } }).catch(() => {});
    const sheet = app.sheet({
      title: t('failoverTitle'),
      body: ({ h: make }) => make('p', {}, t('failoverBody')),
      actions: [{ id: 'decline', label: t('decline') }, { id: 'accept', label: t('accept'), kind: 'primary' }],
      onAction: action => { answered(action === 'accept' ? 'accept_failover' : 'decline_failover'); },
      onClose: () => { clearTimeout(timer); if (offer?.sheet === sheet) offer = null; },
    });
    const left = Date.parse(payload?.grace_deadline ?? '') - Date.now();
    // A timer longer than about 24.8 days fires at once: such a deadline is no deadline.
    if (Number.isFinite(left) && left < 2 ** 31) timer = setTimeout(() => sheet.close('expired'), Math.max(0, left));
    offer = { sheet };
    front();
  }

  const offEvent = app.on('event', event => {
    const payload = event?.payload;
    if (event?.kind === 'device_storage_pressure') onPressure(payload);
    else if (event?.kind === 'device_storage_health') onHealth(payload);
    else if (event?.kind === 'device_storage_staleness') onStaleness(payload);
    else if (event?.kind === 'stranded_pull') banners.set('stranded', { title: t('strandedTitle'), body: words(pendant, payload), lines: [], tone: 'warning' });
    else if (event?.kind === 'failover_offer') { onOffer(payload); return; }
    else return;
    draw();
  });

  function build(shown) {
    return shown.map(([kind, banner]) => h('div', { class: `pendant-warning pendant-warning-${banner.tone}`, role: banner.tone === 'danger' ? 'alert' : 'status', dataset: { pendantWarning: kind } },
      h('div', { class: 'pendant-warning-text' },
        h('p', { class: 'pendant-warning-title' }, banner.title),
        banner.body ? h('p', {}, banner.body) : null,
        banner.lines.map(line => h('p', { class: 'pendant-warning-limit' }, line))),
      h('button', { type: 'button', class: 'icon-button', 'aria-label': t('dismiss'), title: t('dismiss'), dataset: { action: 'dismiss-warning', focus: `dismiss-${kind}` },
        on: { click: () => { banners.delete(kind); draw(); } } }, app.icon('close'))));
  }

  function draw() {
    const shown = [...banners];
    redraw(JSON.stringify(shown), () => build(shown));
  }
  draw();
  return { unmount() { offEvent(); dialog?.sheet.close('unmount'); offer?.sheet.close('unmount'); element.remove(); } };
}
