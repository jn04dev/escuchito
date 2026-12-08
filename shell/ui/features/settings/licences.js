// Licences (PKG-3, SAT-30): the notices that ship with the app, read from the index L14 keeps
// (`third_party/licences/index.json`; build/notices.py checks each file's sha256), listed in
// full: every component the index names (deferred L14 row 2), the libraries inside the app apart
// from the models downloaded on request, each with its licence and its heading (the credits
// PKG-3 asks for). Show notice opens each of the component's files in full, the long ONNX Runtime
// notices among them; a file is read only when opened. The notices stay in the words they were
// written in. An index or a file that cannot be read says so where it would show.
//
// `read(name)` gives a file of the folder as text; by default (`readLicence`) it fetches it
// beside this module. (In the packaged window that fetch is allowed by the content policy's
// `connect-src 'self'`, in src-tauri/tauri.conf.json; a test holds that directive to exactly
// what it needs.) A model's download sheet reads its files the same way (`modelLicenceFiles`).

const FOLDER = new URL('../../third_party/licences/', import.meta.url);

export async function readLicence(name) {
  const response = await globalThis.fetch(new URL(name, FOLDER));
  if (!response.ok) throw new Error(`HTTP ${response.status}`);
  return response.text();
}

// The shipped files of the model the catalogue names `catalogueId`, each `{ path, text }`;
// none when the index lists none. Throws when the index or a file cannot be read.
export async function modelLicenceFiles(catalogueId, read = readLicence) {
  const index = JSON.parse(await read('index.json'));
  const entry = (index.components ?? []).find(component => component.kind === 'model' && component.catalogue_id === catalogueId);
  return Promise.all((entry?.files ?? []).map(async file => ({ path: file.path, text: await read(file.path) })));
}

// One file of a notice in full, under its name.
export const licenceFile = (h, path, text) => h('section', { class: 'licence-file' }, h('p', { class: 'licence-file-name' }, path), h('pre', { class: 'licence-text', tabindex: '0' }, text));

export function mountLicences(body, ctx, { read = readLicence } = {}) {
  const { t, h } = ctx;
  let alive = true;
  const root = h('div', { class: 'licences' }, h('p', { class: 'setting-help section-lead' }, t('licencesLead')));
  body.append(root);

  function item(component) {
    const toggle = h('button', { type: 'button', class: 'button', 'aria-expanded': 'false', dataset: { action: 'licence-toggle' } }, t('showNotice'));
    const notice = h('div', { class: 'licence-notice', id: `licence-notice-${component.id}` });
    toggle.setAttribute('aria-controls', notice.id);
    toggle.addEventListener('click', async () => {
      const open = toggle.getAttribute('aria-expanded') === 'true';
      toggle.setAttribute('aria-expanded', String(!open));
      toggle.replaceChildren(open ? t('showNotice') : t('hideNotice'));
      if (open) { notice.replaceChildren(); return; }
      const files = await Promise.all((component.files ?? []).map(async file => {
        try {
          return licenceFile(h, file.path, await read(file.path));
        } catch (error) {
          return h('section', { class: 'licence-file' }, h('p', { class: 'licence-file-name' }, file.path), h('p', { class: 'licences-problem' }, t('noticeUnreadable', { reason: error.message })));
        }
      }));
      if (alive && toggle.getAttribute('aria-expanded') === 'true') notice.replaceChildren(...files);
    });
    return h('li', { class: 'licence', dataset: { licence: component.id } },
      h('div', { class: 'licence-head' },
        h('div', { class: 'licence-title' }, h('p', { class: 'licence-name' }, component.name), h('p', { class: 'licence-id' }, component.licence ?? '')),
        toggle),
      h('p', { class: 'licence-heading' }, component.heading ?? ''),
      notice);
  }

  (async () => {
    let index;
    try {
      index = JSON.parse(await read('index.json'));
    } catch (error) {
      if (alive) root.append(h('p', { class: 'licences-problem', role: 'alert' }, t('licencesUnreadable', { reason: error.message })));
      return;
    }
    if (!alive) return;
    const components = index.components ?? [];
    const models = components.filter(component => component.kind === 'model');
    const inApp = components.filter(component => component.kind !== 'model');
    root.append(
      h('section', { class: 'licences-app', 'aria-labelledby': 'licences-app-title' },
        h('h3', { id: 'licences-app-title' }, t('licencesInApp')), h('ul', { class: 'licence-list' }, inApp.map(item))),
      h('section', { class: 'licences-models', 'aria-labelledby': 'licences-models-title' },
        h('h3', { id: 'licences-models-title' }, t('licencesModels')),
        h('p', { class: 'setting-help' }, t('licencesModelsHelp')),
        h('ul', { class: 'licence-list' }, models.map(item))));
  })();

  return { unmount() { alive = false; } };
}
