// Audio (AUD-1, AUD-5, AUD-8, AUD-10, SAT-34 as Settings shows it): how long audio is kept, the
// space it uses with 0.2's audio apart, the low-space warning and its level, and the removal of
// the old models after a confirm that lists them again every time (deferred L09 row 10).
import test from 'node:test';
import assert from 'node:assert/strict';
import * as settings from './settings.js';
import { startInFakeWindow } from '../../testing/shell-window.js';
import { FakeEvent } from '../../testing/fake-dom.js';
import { refuse } from '../../testing/fake-library.js';

const words = node => node?.textContent.replace(/\s+/g, ' ').trim() ?? null;
const open = (options = {}) => startInFakeWindow({ hash: '#/settings/audio', overrides: { settings }, ...options });
const status = (doc, key) => doc.querySelector(`[data-setting="${key}"] .setting-status`);
const sheet = doc => doc.querySelector('.sheet');
function set(field, value) {
  field.focus();
  field.value = value;
  field.dispatchEvent(new FakeEvent('input', { bubbles: true }));
  field.dispatchEvent(new FakeEvent('change', { bubbles: true }));
}
// Every call the window makes, in order, through to the fake core.
function recording(calls) {
  return inner => ({ ...inner, call: (method, params) => { calls.push([method, params]); return inner.call(method, params); } });
}

test('Keep audio for offers 30 days, 90 days, 1 year and Forever, and says what goes and what stays (AUD-1, AUD-5)', async () => {
  const { doc } = await open({ core: { settings: { audio_retention_days: 90 } } });
  const select = doc.querySelector('#settings-audio-retention');
  assert.deepEqual([...select.querySelectorAll('option')].map(o => [o.getAttribute('value'), words(o)]),
    [['30', '30 days'], ['90', '90 days'], ['365', '1 year'], ['forever', 'Forever']]);
  assert.equal(select.value, '90');
  const help = words(doc.querySelector('[data-setting="audio_retention_days"] .setting-help'));
  assert.match(help, /transcript/);
  assert.match(help, /speaker names and clips stay/);
});

test('a new retention saves at once; Forever is saved as no limit', async () => {
  const { doc, core, settle } = await open();
  set(doc.querySelector('#settings-audio-retention'), 'forever');
  await settle();
  assert.equal(core.settings().audio_retention_days, null);
  assert.equal(words(status(doc, 'audio_retention_days')), 'Saved');
  assert.equal(doc.querySelector('#settings-audio-retention').value, 'forever');
  set(doc.querySelector('#settings-audio-retention'), '365');
  await settle();
  assert.equal(core.settings().audio_retention_days, 365);
});

test('Space shows the kept audio, the clips, 0.2\'s audio apart, and the free space (AUD-8, AUD-10)', async () => {
  const { doc } = await open();
  const space = words(doc.querySelector('.storage'));
  assert.match(space, /Kept audio\s*96 MB · 14 files/);
  assert.match(space, /Speaker clips\s*1\.2 MB · 18 files/);
  assert.match(space, /Audio from before 1\.0\s*2\.3 GB · 41 files/);
  assert.match(space, /does not play, convert or delete/);
  assert.match(space, /182 GB free of 494 GB/);
  assert.equal(doc.querySelector('.storage-low') === null, true);
  assert.doesNotMatch(space, /null|undefined/);
});

test('the low-space warning shows in Settings when free space is under the level (AUD-8)', async () => {
  const { doc } = await open({ core: { state: ['low-disk'] } });
  const warning = doc.querySelector('.storage-low');
  assert.ok(warning);
  assert.match(words(warning), /3\.2 GB free, under your warning level of 5 GB/);
  assert.match(words(warning), /Nothing stops/);
});

test('raising the level above the free space saves it and the warning appears (SAT-34)', async () => {
  const { doc, core, settle } = await open();
  const floor = doc.querySelector('#settings-disk-floor');
  assert.equal(floor.value, '5');
  set(floor, '200');
  await settle();
  assert.equal(core.settings().disk_free_floor_gb, 200);
  assert.equal(words(status(doc, 'disk_free_floor_gb')), 'Saved');
  assert.match(words(doc.querySelector('.storage-low')), /under your warning level of 200 GB/);
});

test('a level saved while a newer one is being typed still asks for the space again, and leaves the typing alone', async () => {
  const held = [];
  const wrap = inner => ({ ...inner, call: (method, params) => (method === 'settings.set' ? new Promise(done => held.push(() => done(inner.call(method, params)))) : inner.call(method, params)) });
  const { doc, core, settle } = await open({ wrap });
  const floor = doc.querySelector('#settings-disk-floor');
  set(floor, '200');
  await settle();
  floor.value = '300';
  floor.dispatchEvent(new FakeEvent('input', { bubbles: true }));
  while (held.length) held.shift()();
  await settle();
  assert.equal(core.settings().disk_free_floor_gb, 200);
  assert.equal(floor.value, '300');
  assert.match(words(doc.querySelector('.storage-low')), /under your warning level of 200 GB/);
});

test('a level that is not a number from 0 to 10,000 is refused here and kept in its field', async () => {
  const { doc, core, settle } = await open();
  const floor = doc.querySelector('#settings-disk-floor');
  for (const bad of ['-1', '10001', 'many', '']) {
    set(floor, bad);
    await settle();
    assert.equal(core.settings().disk_free_floor_gb, 5, bad);
    assert.equal(status(doc, 'disk_free_floor_gb').dataset.state, 'invalid', bad);
    assert.equal(floor.value, bad);
  }
  set(floor, '7.5');
  await settle();
  assert.equal(core.settings().disk_free_floor_gb, 7.5);
});

test('Remove old models lists what it would remove, and removes it only on the confirm (AUD-8, SAT-34)', async () => {
  const calls = [];
  const { doc, settle } = await open({ wrap: recording(calls) });
  doc.querySelector('[data-action="remove-obsolete"]').click();
  await settle();
  assert.deepEqual(calls.filter(([method]) => method === 'models.remove_obsolete').map(([, params]) => params), [{ confirm: false }]);
  const listed = words(sheet(doc));
  assert.match(listed, /mlx-community\/whisper-large-v3-turbo/);
  assert.match(listed, /a folder, 1\.6 GB/);
  assert.match(listed, /mlx-community\/Qwen3-4B-Instruct-2507-4bit/);
  assert.match(listed, /a link: only the link goes, not what it points to/);
  assert.match(listed, /\/fake-core\/hf/);
  assert.match(listed, /1\.6 GB in all/);
  sheet(doc).querySelector('[data-action="remove"]').click();
  await settle();
  const removal = calls.filter(([method]) => method === 'models.remove_obsolete').map(([, params]) => params);
  assert.deepEqual(removal[1], { confirm: true, targets: ['/fake-core/hf/models--mlx-community--whisper-large-v3-turbo', '/fake-core/hf/models--mlx-community--Qwen3-4B-Instruct-2507-4bit'] });
  assert.ok([...doc.querySelectorAll('.toast')].some(toast => /Removed 2 old models; 1\.6 GB freed/.test(words(toast))));
  assert.ok(calls.filter(([method]) => method === 'storage.usage').length >= 2, 'the space is asked again');
});

test('Cancel removes nothing; the next press lists again (deferred L09 row 10)', async () => {
  const calls = [];
  const { doc, settle } = await open({ wrap: recording(calls) });
  doc.querySelector('[data-action="remove-obsolete"]').click();
  await settle();
  sheet(doc).querySelector('[data-action="cancel"]').click();
  await settle();
  doc.querySelector('[data-action="remove-obsolete"]').click();
  await settle();
  assert.deepEqual(calls.filter(([method]) => method === 'models.remove_obsolete').map(([, params]) => params), [{ confirm: false }, { confirm: false }]);
});

test('a removal the core refuses says why, and the next press lists again before any confirm', async () => {
  const calls = [];
  let refuseOnce = true;
  const refusing = inner => ({ ...inner, call: (method, params) => {
    calls.push([method, params]);
    if (method === 'models.remove_obsolete' && params?.confirm && refuseOnce) {
      refuseOnce = false;
      return Promise.reject(new Error('ObsoleteRefused: the cache or an entry in it changed since the confirm; nothing was removed (ask again and confirm the new list)'));
    }
    return inner.call(method, params);
  } });
  const { doc, settle } = await open({ wrap: refusing });
  doc.querySelector('[data-action="remove-obsolete"]').click();
  await settle();
  sheet(doc).querySelector('[data-action="remove"]').click();
  await settle();
  assert.match(words(doc.querySelector('[data-setting="old-models"] .setting-status')), /changed since the confirm; nothing was removed/);
  doc.querySelector('[data-action="remove-obsolete"]').click();
  await settle();
  const asked = calls.filter(([method]) => method === 'models.remove_obsolete').map(([, params]) => params.confirm);
  assert.deepEqual(asked, [false, true, false]);
  assert.ok(sheet(doc), 'listed again, in a new sheet');
});

test('with no old models left, the press says so and opens nothing', async () => {
  const { doc, settle, app } = await open();
  await app.call('models.remove_obsolete', { confirm: false });
  await app.call('models.remove_obsolete', { confirm: true, targets: ['/fake-core/hf/models--mlx-community--whisper-large-v3-turbo', '/fake-core/hf/models--mlx-community--Qwen3-4B-Instruct-2507-4bit'] });
  doc.querySelector('[data-action="remove-obsolete"]').click();
  await settle();
  assert.equal(sheet(doc) === null, true);
  assert.match(words(doc.querySelector('[data-setting="old-models"] .setting-status')), /No old models are left in \/fake-core\/hf/);
});

test('the space is asked again, and shown, when the library changes', async () => {
  let kept = 96_000_000;
  const growing = inner => ({ ...inner, call: async (method, params) => {
    const answer = await inner.call(method, params);
    if (method === 'storage.usage') answer.kept.bytes = kept;
    return answer;
  } });
  const { doc, settle, app } = await open({ wrap: growing });
  assert.match(words(doc.querySelector('.storage')), /Kept audio\s*96 MB/);
  kept = 120_000_000;
  await app.call('people.rename', { person_id: 1, name: 'Ana Otra' });
  await settle();
  assert.match(words(doc.querySelector('.storage')), /Kept audio\s*120 MB/);
});

test('a refused retention says Not saved, with the core\'s reason', async () => {
  const { doc, settle } = await open({ core: { handlers: { 'settings.set': () => refuse('ValueError', 'audio_retention_days must be 30, 90, 365 or null (forever)') } } });
  set(doc.querySelector('#settings-audio-retention'), '90');
  await settle();
  assert.equal(words(status(doc, 'audio_retention_days')), 'Not saved: audio_retention_days must be 30, 90, 365 or null (forever)');
  assert.equal(doc.querySelector('#settings-audio-retention').value, '30');
});
