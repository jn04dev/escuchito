// The pendant's nickname (UI-11), as 0.2.10 renamed it (app.js `saveDeviceNickname`): a sheet
// with one field, the name used only in Escuchito (blank gives back the name the pendant
// advertises). It is saved through `device.rename` for the pendant the sheet was opened for,
// so a pairing in between is refused by the core, not applied to the new one. The sheet is a
// layer of its own: status pushes redraw the panels under it, never the field being typed in.
// More than 64 characters is refused here, as the core would (device_names.py).
const LIMIT = 64;

export function openRename(pendant) {
  const { app, t } = pendant;
  const device = pendant.device();
  if (!device?.claimed || pendant.stopped()) return;
  const deviceId = device.id ?? null;
  let busy = false;
  let field = null;

  const sheet = app.sheet({
    title: t('renamePendant'),
    body: ({ h }) => {
      field = h('input', { type: 'text', id: 'pendant-nickname', autocomplete: 'off', spellcheck: 'false', placeholder: t('nicknameRestore'), dataset: { nickname: '' },
        on: { keydown: event => { if (event.key === 'Enter' && !event.isComposing) { event.preventDefault(); save(); } } } });
      field.value = device.nickname ?? '';
      return [h('label', { class: 'pendant-field', for: 'pendant-nickname' }, t('nickname')), field, h('p', { class: 'pendant-hint' }, t('nicknameHint'))];
    },
    actions: [{ id: 'cancel', label: t('cancel') }, { id: 'save', label: t('save'), kind: 'primary' }],
    onAction: id => { if (id !== 'save') return !busy; save(); return false; },
  });

  function setBusy(value) {
    busy = value;
    for (const button of sheet.element.querySelectorAll('.sheet-actions button')) button.disabled = value;
  }

  async function save() {
    if (busy) return;
    const name = field.value;
    if ([...name.trim()].length > LIMIT) { app.toast(t('nicknameTooLong'), { kind: 'error' }); return; }
    if (!deviceId) { app.toast(t('unavailable'), { kind: 'error' }); return; }
    setBusy(true);
    try {
      await app.rpc.call('device.rename', { device_id: deviceId, name });
      sheet.close('saved');
    } catch {
      setBusy(false);
      app.toast(t('nicknameSaveFailed'), { kind: 'error' });
    }
  }
  return sheet;
}
