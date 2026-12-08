// The window's layout (UI-1; css/layout.css): the sidebar with the wordmark, the calendar's
// slot and, at its foot, the pendant's; the main area with the top bar (the search field, the
// theme button, the three-dots menu), the global banners, and the content: the main column's
// slots (People, Voices to name, Recent) or a page, with the reader's layer over the right 62%.
// Each slot is an element marked `data-slot="<name>"`; the shell mounts a feature into it.
// `relabel(t)` puts the words in the current language.
import { brandMark } from '../../brand.js';

export const SLOTS = Object.freeze(['calendar', 'pendant', 'search', 'people', 'voices', 'recent', 'page', 'reader', 'notice']);
// Language keys `relabel` takes from tables (the lint sees only quoted keys in a call of
// `t`; i18n-tables.test.mjs checks these).
export const BUTTON_LABELS = Object.freeze({ themeButton: 'appearance', moreButton: 'more' });
export const SLOT_LABELS = Object.freeze({ people: 'people', voices: 'voices', recent: 'recent' });

export function renderLayout({ doc, h, icon }) {
  const slot = (name, props = {}, ...children) => h(props.tag ?? 'div', { ...props, tag: undefined, dataset: { slot: name, ...props.dataset } }, ...children);
  const mark = h('span', { class: 'wordmark-mark', 'aria-hidden': 'true' });
  mark.innerHTML = brandMark();
  const searchInput = h('input', { type: 'search', autocomplete: 'off', spellcheck: 'false', dataset: { searchInput: '' } });
  const updateButton = h('button', { type: 'button', class: 'button update-pill', hidden: true, dataset: { action: 'update' } });
  const themeButton = h('button', { type: 'button', class: 'icon-button', 'aria-haspopup': 'menu', 'aria-expanded': 'false', dataset: { action: 'theme' } }, icon('theme'));
  const moreButton = h('button', { type: 'button', class: 'icon-button', 'aria-haspopup': 'menu', 'aria-expanded': 'false', dataset: { action: 'more' } }, icon('more'));
  const banners = h('div', { class: 'banners', 'aria-live': 'polite' });
  const mainColumn = h('main', { class: 'main-column' }, slot('people', { tag: 'section' }), slot('voices', { tag: 'section' }), slot('recent', { tag: 'section' }));
  const page = slot('page', { tag: 'main', class: 'page', hidden: true });
  const reader = slot('reader', { class: 'reader-layer', role: 'region', 'aria-hidden': 'true' });
  const sidebar = h('aside', { class: 'sidebar' },
    h('div', { class: 'wordmark' }, mark, h('span', { class: 'wordmark-word' }, 'escuchito')),
    slot('calendar', { class: 'sidebar-calendar' }),
    slot('pendant', { class: 'sidebar-foot' }));
  const topbar = h('header', { class: 'topbar' },
    slot('search', { class: 'topbar-search' }, icon('search'), searchInput),
    h('div', { class: 'topbar-actions' }, updateButton, themeButton, moreButton));
  const toasts = h('div', { class: 'toasts' });
  const layers = h('div', { class: 'layers' });
  const root = h('div', { class: 'app', dataset: { route: 'home' } },
    sidebar,
    h('div', { class: 'main-area' }, topbar, banners, h('div', { class: 'content' }, mainColumn, page, reader)),
    slot('notice', { hidden: true }), toasts, layers);
  const slots = Object.fromEntries(SLOTS.map(name => [name, root.querySelector(`[data-slot="${name}"]`)]));

  function relabel(t) {
    sidebar.setAttribute('aria-label', t('library'));
    searchInput.setAttribute('aria-label', t('search'));
    searchInput.setAttribute('placeholder', t('searchPlaceholder'));
    for (const [button, key] of [[themeButton, BUTTON_LABELS.themeButton], [moreButton, BUTTON_LABELS.moreButton]]) {
      button.setAttribute('aria-label', t(key));
      button.setAttribute('title', t(key));
    }
    banners.setAttribute('aria-label', t('status'));
    reader.setAttribute('aria-label', t('reader'));
    for (const [name, key] of Object.entries(SLOT_LABELS)) slots[name].setAttribute('aria-label', t(key));
  }

  return { root, slots, searchInput, updateButton, themeButton, moreButton, banners, mainColumn, page, reader, toasts, layers, relabel };
}
