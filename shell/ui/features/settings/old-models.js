// The removal of 0.2's old models (AUD-8, SAT-34): the speech and summary models Escuchito 0.2
// downloaded into the shared Hugging Face cache, which 1.0 no longer uses. It runs only on the
// user's action, after a confirm that names exactly what goes (`models.remove_obsolete` with
// `confirm: false` lists it; the core keeps that list as this session's confirm). Every press
// lists again before its confirm (deferred L09 row 10): a list is used once, by the confirm it
// was shown in, and a refused removal, which removes nothing, is followed by a fresh list on the
// next press. A link is unlinked, never followed (the sheet says so).
import { bytes } from './format.js';
import { reasonOf, settingRow } from './form.js';

export function mountOldModels(body, ctx, { afterRemoval }) {
  const { app, t, h } = ctx;
  const locale = app.i18n.locale();
  let alive = true;
  const button = h('button', { type: 'button', class: 'button', dataset: { action: 'remove-obsolete' } }, t('obsoleteAction'));
  const { row, status } = settingRow(ctx, { key: 'old-models', label: t('obsolete'), labelFor: null, help: t('obsoleteHelp'), control: button });
  const say = (state, text) => { status.dataset.state = state; status.replaceChildren(...(text ? [state === 'failed' ? app.icon('warning') : null, text].filter(Boolean) : [])); };

  async function remove(plan) {
    button.disabled = true;
    try {
      const done = await app.call('models.remove_obsolete', { confirm: true, targets: plan.targets.map(target => target.path) });
      const count = done.removed?.length ?? 0;
      const freed = bytes(done.freed_bytes, locale);
      app.toast(count === 1 ? t('obsoleteRemovedOne', { freed }) : t('obsoleteRemovedMany', { count, freed }));
      say('', '');
      afterRemoval();
    } catch (error) {
      if (alive) say('failed', reasonOf(error));
    } finally {
      button.disabled = false;
    }
  }

  async function ask() {
    say('', '');
    button.disabled = true;
    let plan;
    try {
      plan = await app.call('models.remove_obsolete', { confirm: false });
    } catch (error) {
      if (alive) say('failed', reasonOf(error));
      return;
    } finally {
      button.disabled = false;
    }
    if (!alive) return;
    if (!plan.targets?.length) { say('none', t('obsoleteNone', { root: plan.root })); return; }
    app.sheet({
      title: t('obsoleteTitle'),
      body: ({ h: make }) => make('div', { class: 'settings-sheet' },
        make('p', {}, t('obsoleteWhere', { root: plan.root })),
        make('ul', { class: 'obsolete-list' }, plan.targets.map(target => make('li', {},
          make('span', { class: 'obsolete-repo' }, target.repo), ' ',
          make('span', { class: 'obsolete-kind' }, target.kind === 'symlink' ? t('obsoleteLink') : t('obsoleteFolder', { size: bytes(target.bytes, locale) }))))),
        make('p', {}, t('obsoleteTotal', { size: bytes(plan.total_bytes, locale) })),
        make('p', { class: 'setting-help' }, t('obsoleteNothingElse'))),
      actions: [{ id: 'cancel', label: t('cancel') }, { id: 'remove', label: t('obsoleteRemove'), kind: 'danger' }],
      onAction: id => { if (id === 'remove') remove(plan); },
    });
  }

  button.addEventListener('click', ask);
  body.append(row);
  return { unmount() { alive = false; } };
}
