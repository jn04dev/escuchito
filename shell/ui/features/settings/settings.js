// Settings (L20): every section of UI-13 and the Licences screen. The names and arguments
// below are the contract of plan 6.3 (L16's stub):
//
//   mountSettings(host, app, section)   the Settings page (#/settings/<section>); `section` is
//                                       one of SECTIONS, or null (or not a section) for the first
//   mountModelStep(host, app)           the models' install and download, which first-run
//                                       setup embeds (MOD-6): the Transcription section's list
// The Pendant section embeds pendant.mountPendantSettings (L21).
//
// The page is a header (Back, the title), the list of sections and the one section shown.
// The shell mounts the page again for each section (the route names it). Each section is a
// module of this folder, mounted as `mount(body, ctx)` and answering `{ unmount() }`; `ctx`
// holds `app`, its translator `t`, `h`, `icon`, `doc`, and `kept` (the savers' state, form.js).
// A change of language draws the page again in the new words. Back, and Esc outside a text
// field, return to the home.
import { svgIcon } from '../../ui/dom.js';
import { mountGeneral } from './general.js';
import { mountDayParts } from './day-parts.js';
import { mountTranscription } from './transcription.js';
import { mountModels } from './models.js';
import { mountAudio } from './audio.js';
import { mountSpeakers } from './speakers.js';
import { mountPendantSection } from './pendant-section.js';
import { mountFiles } from './files.js';
import { mountLicences } from './licences.js';

export const SECTIONS = Object.freeze(['general', 'day-parts', 'transcription', 'audio', 'speakers', 'pendant', 'files', 'licences']);

// Each section's title, a quoted key apiece (the language lint reads only quoted keys).
const TITLES = Object.freeze({
  general: t => t('sectionGeneral'),
  'day-parts': t => t('sectionDayParts'),
  transcription: t => t('sectionTranscription'),
  audio: t => t('sectionAudio'),
  speakers: t => t('sectionSpeakers'),
  pendant: t => t('sectionPendant'),
  files: t => t('sectionFiles'),
  licences: t => t('sectionLicences'),
});

// The section a link was pressed for, so that its link holds focus once the shell has mounted
// the page again for it.
let pressed = null;

function mountFrame(host, app, id, mountBody) {
  const { h, doc } = app;
  let body = null;
  let root = null;
  const kept = new Map();   // each saver's state, across a redraw (form.js)

  function draw() {
    const t = app.i18n.forModule('settings');
    const focused = root?.contains(doc.activeElement) ? doc.activeElement.id : '';
    body?.unmount?.();
    const titleId = `settings-section-${id}`;
    const nav = h('nav', { class: 'settings-nav', 'aria-label': t('sections') },
      h('ul', {}, SECTIONS.map(section => h('li', {},
        h('a', {
          href: `#/settings/${section}`, 'aria-current': section === id ? 'page' : null,
          on: { click: event => { event.preventDefault(); pressed = section; app.router.navigate({ name: 'settings', section }); } },
        }, TITLES[section](t))))));
    const content = h('div', { class: 'settings-body' });
    root = h('div', { class: 'settings' },
      h('header', { class: 'settings-header' },
        h('button', { type: 'button', class: 'icon-button', 'aria-label': t('back'), title: t('back'), dataset: { action: 'settings-back' }, on: { click: goHome } }, svgIcon(doc, 'back')),
        h('h1', {}, t('title'))),
      h('div', { class: 'settings-columns' }, nav,
        h('section', { class: 'settings-section', 'aria-labelledby': titleId },
          h('h2', { id: titleId }, TITLES[id](t)), content)));
    host.replaceChildren(root);
    body = mountBody(content, { app, t, h, icon: app.icon, doc, kept });
    const again = focused && root.querySelector(`#${focused}`);
    if (again) again.focus();
  }

  function goHome() { app.router.navigate({ name: 'home' }); }

  draw();
  if (pressed === id) root.querySelector('.settings-nav [aria-current="page"]')?.focus();
  pressed = null;
  const offLanguage = app.i18n.onChange(draw);
  const offKeys = app.keys.register('settings', host, (name, _event, { inText }) => {
    if (name !== 'escape' || inText) return false;
    goHome();
    return true;
  });
  return {
    unmount() {
      offLanguage();
      offKeys();
      body?.unmount?.();
      host.replaceChildren();
    },
  };
}

const BODIES = Object.freeze({
  general: mountGeneral, 'day-parts': mountDayParts, transcription: mountTranscription, audio: mountAudio,
  speakers: mountSpeakers, pendant: mountPendantSection, files: mountFiles,
  licences: (body, ctx) => mountLicences(body, ctx),
});

export function mountSettings(host, app, section) {
  const id = SECTIONS.includes(section) ? section : SECTIONS[0];
  return mountFrame(host, app, id, BODIES[id]);
}

// First-run setup's model step (MOD-6): the models with their download, as Transcription shows
// them, in the core's language (drawn again when it changes).
export function mountModelStep(host, app) {
  let list = null;
  const draw = () => {
    list?.unmount();
    const t = app.i18n.forModule('settings');
    list = mountModels(host, { app, t, h: app.h, icon: app.icon, doc: app.doc, kept: new Map() });
  };
  draw();
  const off = app.i18n.onChange(draw);
  return { unmount() { off(); list.unmount(); } };
}
