// Importing audio files (UI-12), as 0.2.10 did (app.js `importFiles`, its drag and drop): the
// shell's file picker (`choose_files`, which refuses anything but audio by extension) or files
// dropped on the window (the shell's `tauri://drag-*` window events, the window being
// `dragDropEnabled`), sent to the core as one `ingest_paths` command. A dropped file is not
// checked here: the core decodes it, and a file it cannot read fails as a part (W15). Nothing
// is imported before consent (W16: setup.checkConsent, the rule's one owner). A file the core
// already holds is named in a toast (W10, PD-9 option 3: the core raises `duplicate_ingest`
// and gives no presentation of its own).
import { checkConsent } from '../setup/setup.js';
import { svgIcon } from '../../ui/dom.js';

export function mountImport(host, pendant) {
  const { app, t } = pendant;
  const { h } = app;
  const label = h('span', {}, t('importAudio'));
  const icon = h('span', { class: 'pendant-import-icon' }, svgIcon(app.doc, 'import'));
  const button = h('button', { type: 'button', class: 'pendant-import', dataset: { action: 'import' }, on: { click: choose } }, icon, label);
  const overlayWords = h('p', {}, t('dropAudio'));
  const overlay = h('div', { class: 'pendant-drop', hidden: true, 'aria-hidden': 'true', dataset: { dropOverlay: '' } }, overlayWords);
  host.append(button, overlay);

  function relabel() {
    button.setAttribute('aria-label', t('importAudio'));
    button.setAttribute('title', t('importAudio'));
    label.textContent = t('importAudio');
    overlayWords.textContent = t('dropAudio');
    button.disabled = pendant.stopped() || !pendant.status();
  }

  const consented = () => checkConsent(app, t('importNeedsConsent'));

  async function ingest(paths) {
    if (!paths.length || !consented()) return;
    try {
      await app.call('command', { kind: 'ingest_paths', payload: { paths } });
      app.toast(t('importQueued'));
    } catch { /* the shell shows the core's refusal (W33) */ }
  }

  async function choose() {
    if (!consented()) return;
    let paths;
    try {
      paths = await app.rpc.native('choose_files');
    } catch (problem) {
      app.toast(problem.message, { kind: 'error' });
      return;
    }
    await ingest(Array.isArray(paths) ? paths.filter(path => typeof path === 'string') : []);
  }

  const show = on => { overlay.hidden = !on; };
  // A bridge that cannot listen leaves the picker as the one way in.
  const listen = (name, fn) => app.onWindowEvent(name, fn).catch(() => () => {});
  const listening = [
    listen('tauri://drag-enter', () => show(true)),
    listen('tauri://drag-leave', () => show(false)),
    listen('tauri://drag-drop', event => {
      show(false);
      const paths = event?.payload?.paths;
      ingest(Array.isArray(paths) ? paths.filter(path => typeof path === 'string') : []);
    }),
  ];
  const offDuplicate = app.on('event', event => {
    if (event?.kind === 'duplicate_ingest') app.toast(t('alreadyImported', { name: String(event.payload?.original_name ?? '') }));
  });

  const off = pendant.on(relabel);
  relabel();
  return {
    unmount() {
      off();
      offDuplicate();
      for (const pending of listening) pending.then(end => end());
      button.remove();
      overlay.remove();
    },
  };
}
