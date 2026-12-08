// Multi-device file sources in Settings -> Files (v1.1):
// 1. Opt-in USB Mass-Storage recorders (matched by volume UUID, read-only copy-verify-mark,
//    optional user-triggered eject; DJI Mic 2, Sony ICD-TX660/UX570, Zoom, Rode, OM System, Philips).
// 2. Apple Watch & iPhone via iCloud Drive Escuchito Inbox + two Apple Shortcuts (zero Full Disk Access).
// 3. Plaud zero-code Watch Folder bridge tip (plaude-archiver -> Escuchito Watch Folder).
import { createSaver, settingRow } from './form.js';
import { svgIcon } from '../../ui/dom.js';

export function mountUsbRecorders(ctx, pick) {
  const { app, t, h, doc } = ctx;
  const list = h('ul', { class: 'watch-folders usb-recorders' });
  const add = h('button', { type: 'button', class: 'button', dataset: { action: 'add-usb-recorder' } }, svgIcon(doc, 'folder'), t('addUsbRecorder'));
  const usbRow = settingRow(ctx, {
    key: 'usb_recorders',
    label: t('usbRecorders'),
    help: t('usbRecordersHelp'),
    control: [list, h('div', { class: 'setting-actions' }, add)],
  });

  let recorders = [];
  let mountedByUuid = new Map();

  async function refreshMounted() {
    try {
      const reply = await app.rpc.call('usb.status');
      mountedByUuid = new Map((reply?.recorders ?? []).map(r => [r.volume_uuid, r]));
    } catch {
      mountedByUuid = new Map();
    }
    drawRecorders();
  }

  function drawRecorders() {
    list.replaceChildren(...(recorders.length
      ? recorders.map(rec => {
        const live = mountedByUuid.get(rec.volume_uuid);
        const detail = rec.subpath ? `${rec.label} / ${rec.subpath}` : rec.label;
        const badge = live?.mounted ? t('usbMounted') : t('usbDisconnected');
        const ejectBtn = live?.mounted
          ? h('button', {
            type: 'button',
            class: 'button',
            dataset: { action: 'eject-usb-recorder' },
            'aria-label': t('ejectUsbNamed', { label: rec.label }),
            on: {
              click: () => app.call('usb.eject', { volume_uuid: rec.volume_uuid })
                .then(() => { app.toast(t('usbEjectedToast', { label: rec.label })); return refreshMounted(); })
                .catch(() => {}),
            },
          }, t('ejectUsb'))
          : null;
        return h('li', { class: 'watch-folder usb-recorder' },
          h('span', { class: 'folder-path' }, detail),
          h('span', { class: 'usb-state' }, badge),
          ejectBtn,
          h('button', {
            type: 'button',
            class: 'button',
            dataset: { action: 'remove-usb-recorder' },
            'aria-label': t('removeUsbNamed', { label: rec.label }),
            on: { click: () => saveRecorders(recorders.filter(one => one.volume_uuid !== rec.volume_uuid)) },
          }, t('remove')));
      })
      : [h('li', { class: 'watch-folder-none' }, t('usbRecordersNone'))]));
  }

  const saver = createSaver(ctx, 'usb_recorders', usbRow.status, settings => {
    recorders = [...(settings.usb_recorders ?? [])];
    drawRecorders();
  });
  const saveRecorders = next => {
    recorders = next;
    drawRecorders();
    saver.save({ usb_recorders: next });
  };

  add.addEventListener('click', async () => {
    const path = await pick();
    if (!path) return;
    try {
      const info = await app.call('usb.resolve_volume', { path });
      if (!info?.volume_uuid) return;
      if (recorders.some(r => r.volume_uuid === info.volume_uuid)) {
        app.toast(t('usbAlreadyAdded', { label: info.label }));
        return;
      }
      saveRecorders([...recorders, {
        volume_uuid: info.volume_uuid,
        label: info.label,
        subpath: info.subpath ?? '',
        enabled: true,
      }]);
      refreshMounted();
    } catch {
      // app.call already surfaces the refusal toast.
    }
  });

  refreshMounted();
  return { row: usbRow.row, sync: () => { saver.sync(); } };
}

export function mountAppleAndPlaudGuides(ctx, { pick, addWatchFolder }) {
  const { app, t, h, doc } = ctx;

  function openShortcutsGuide() {
    const content = h('div', { class: 'settings-sheet' },
      h('p', null, t('icloudGuideLead')),
      h('h3', null, t('shortcutRecordTitle')),
      h('ol', { class: 'guide-steps' },
        h('li', null, t('shortcutRecordStep1')),
        h('li', null, t('shortcutRecordStep2')),
        h('li', null, t('shortcutRecordStep3'))),
      h('h3', null, t('shortcutShareTitle')),
      h('ol', { class: 'guide-steps' },
        h('li', null, t('shortcutShareStep1')),
        h('li', null, t('shortcutShareStep2')),
        h('li', null, t('shortcutShareStep3'))),
      h('p', { class: 'setting-help' }, t('icloudNoFdaNote')));
    app.sheet({
      title: t('icloudGuideTitle'),
      body: content,
      actions: [{ id: 'close', label: t('closeGuide'), primary: true }],
      onAction: () => {},
    });
  }

  const connectIcloud = h('button', {
    type: 'button',
    class: 'button',
    dataset: { action: 'connect-icloud-inbox' },
    on: {
      click: async () => {
        const path = await pick();
        if (path) addWatchFolder(path);
      },
    },
  }, svgIcon(doc, 'folder'), t('connectIcloudInbox'));
  const guideBtn = h('button', {
    type: 'button',
    class: 'button',
    dataset: { action: 'open-shortcuts-guide' },
    on: { click: openShortcutsGuide },
  }, t('shortcutsGuideButton'));
  const icloudRow = settingRow(ctx, {
    key: 'icloud_shortcuts',
    label: t('icloudShortcuts'),
    help: t('icloudShortcutsHelp'),
    control: [h('div', { class: 'setting-actions' }, connectIcloud, guideBtn)],
  });

  const plaudTip = h('p', { class: 'setting-help device-tip', dataset: { tip: 'plaud-bridge' } }, t('plaudBridgeBody'));
  const plaudRow = settingRow(ctx, {
    key: 'plaud_bridge',
    label: t('plaudBridge'),
    help: t('plaudBridgeHelp'),
    control: [plaudTip],
  });

  return { icloudRow: icloudRow.row, plaudRow: plaudRow.row };
}
