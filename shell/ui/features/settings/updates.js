// Software Updates panel mounted inside Settings -> General.
// Shows current vs. available version, signed release notes, live download progress,
// active recording/sync/transcription refusal guard, and one-click Download & Install.
// With "Install updates automatically" on, one quiet line says what the core's idle
// auto-updater is doing (`auto` in updater.status): downloading in the background, ready
// for the next idle window, or trying again later. It never shows an error dialog.
import { bytes, percent } from './format.js';
import { svgIcon } from '../../ui/dom.js';

function liveBusy(appStatus) {
  if (!appStatus) return false;
  if (['recording', 'paused', 'transcribing'].includes(appStatus.state)) return true;
  const sync = appStatus.device?.sync;
  if (sync && ['syncing', 'preparing'].includes(sync.state) && !sync.stale) return true;
  if (appStatus.device?.pairing?.phase && !['idle', 'paired', 'failed'].includes(appStatus.device.pairing.phase)) return true;
  return false;
}

export function mountUpdates(body, ctx) {
  const { app, t, h, doc } = ctx;
  const locale = app.i18n.locale();
  const host = h('div', { class: 'setting', dataset: { setting: 'updates' } });
  body.append(host);

  let alive = true;

  function draw() {
    if (!alive) return;
    const snap = app.updates?.snapshot?.() ?? null;
    const appStatus = app.state.status();
    const version = snap?.current_version || appStatus?.version || '—';
    const state = snap?.state || 'idle';
    const available = snap?.available ?? null;
    const busyInstalling = ['downloading', 'verifying', 'installing'].includes(state);
    const busyChecking = state === 'checking';
    const workBlocked = liveBusy(appStatus) || Boolean(snap?.blocked_reason);
    const ineligible = snap?.install_eligible === false;

    let summaryText = t('updatesCurrentVersion', { version });
    if (busyChecking) summaryText = t('updatesChecking');
    else if (state === 'up_to_date') summaryText = t('updatesUpToDate', { version });
    else if (state === 'available' && available) summaryText = t('updatesAvailableSummary', { current: version, next: available.version });
    else if (state === 'downloading' && available) summaryText = t('updatesDownloadingSummary', { version: available.version });
    else if (state === 'verifying' && available) summaryText = t('updatesVerifyingSummary', { version: available.version });
    else if (state === 'installing' && available) summaryText = t('updatesInstallingSummary', { version: available.version });

    const checkBtn = h('button', {
      type: 'button',
      class: 'button',
      disabled: busyChecking || busyInstalling,
      dataset: { action: 'update-check' },
      on: { click: () => app.updates?.check?.({ userInitiated: true }).catch(() => {}) },
    }, busyChecking ? t('updatesChecking') : t('updatesCheckButton'));

    const children = [
      h('span', { class: 'setting-label' }, t('updatesTitle')),
      h('div', { class: 'setting-control' },
        h('span', { class: 'update-summary', dataset: { updateState: state } }, summaryText),
        checkBtn),
      h('p', { class: 'setting-help' }, t('updatesHelp')),
    ];

    const autoLine = autoStatus(snap, available);
    if (autoLine) {
      children.push(h('p', { class: 'setting-help update-auto', role: 'status', dataset: { updateAuto: snap.auto.state } }, autoLine));
    }

    if (state === 'failed' && snap?.error) {
      children.push(
        h('p', { class: 'update-error', role: 'alert', dataset: { updateError: '' } },
          app.icon('warning'),
          h('span', {}, t('updatesFailed', { reason: snap.error }))),
      );
    }

    if (available && ['available', 'downloading', 'verifying', 'installing'].includes(state)) {
      const cardParts = [
        h('div', { class: 'update-card-head' },
          h('div', { class: 'update-card-title' },
            h('p', { class: 'update-version' }, t('updatesVersionHeading', { version: available.version })),
            h('p', { class: 'update-meta' }, t('updatesMeta', {
              current: version,
              size: bytes(available.size_bytes ?? 0, locale),
            })))),
      ];

      if (available.release_notes) {
        cardParts.push(h('pre', { class: 'update-notes', tabindex: '0' }, available.release_notes));
      }

      if (workBlocked && !busyInstalling) {
        cardParts.push(
          h('p', { class: 'update-guard', role: 'status', dataset: { updateBlocked: '' } },
            app.icon('warning'),
            h('span', {}, t('updatesBlockedActive'))),
        );
      } else if (ineligible && !busyInstalling) {
        cardParts.push(
          h('p', { class: 'update-guard', role: 'status', dataset: { updateIneligible: '' } },
            app.icon('warning'),
            h('span', {}, snap.install_ineligible_reason || t('updatesIneligible'))),
        );
      }

      if (state === 'downloading') {
        const done = snap?.progress?.done ?? 0;
        const total = snap?.progress?.total || available.size_bytes || 1;
        cardParts.push(
          h('div', { class: 'update-progress' },
            h('progress', { max: String(total), value: String(done), 'aria-label': t('updatesProgressLabel', { version: available.version }) }),
            h('p', { class: 'update-progress-text' }, t('updatesDownloadingDetail', {
              percent: percent(done, total, locale),
              done: bytes(done, locale),
              total: bytes(total, locale),
            }))),
          h('div', { class: 'setting-actions' },
            h('button', {
              type: 'button',
              class: 'button',
              dataset: { action: 'update-cancel' },
              on: { click: () => app.updates?.cancel?.().catch(() => {}) },
            }, t('updatesCancel'))),
        );
      } else if (state === 'verifying') {
        cardParts.push(h('p', { class: 'update-stage' }, t('updatesVerifying')));
      } else if (state === 'installing') {
        cardParts.push(h('p', { class: 'update-stage' }, t('updatesInstalling')));
      } else {
        cardParts.push(
          h('div', { class: 'setting-actions' },
            h('button', {
              type: 'button',
              class: 'button button-primary',
              disabled: workBlocked || ineligible,
              dataset: { action: 'update-install' },
              on: { click: () => app.updates?.install?.().catch(() => {}) },
            }, svgIcon(doc, 'download'), t('updatesDownloadInstall'))),
        );
      }

      children.push(h('div', { class: 'update-card', dataset: { updateVersion: available.version } }, ...cardParts));
    }

    host.replaceChildren(...children);
  }

  function autoStatus(snap, available) {
    const auto = snap?.auto;
    if (!auto?.enabled) return null;
    if (auto.state === 'downloading' && auto.version) return t('updatesAutoDownloading', { version: auto.version });
    if (auto.state === 'ready' && auto.version) return t('updatesAutoReady', { version: auto.version });
    if (auto.rejected_version && auto.rejected_version === available?.version) return t('updatesAutoRejected', { version: auto.rejected_version });
    if (auto.last_error) return t('updatesAutoRetry');
    return null;
  }

  draw();
  const offUpdates = app.updates?.on?.(draw) ?? (() => {});
  const offStatus = app.state.on(draw);
  app.updates?.refresh?.().catch(() => {});

  return {
    unmount() {
      alive = false;
      offUpdates();
      offStatus();
    },
  };
}
