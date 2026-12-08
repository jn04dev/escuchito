// Phase 2A UI tests: multi-pendant switcher, buttonless explicit UI confirm, and calm DevKit 2 live-only state.
import test from 'node:test';
import assert from 'node:assert/strict';
import { startPendant } from '../../testing/pendant-window.js';

const text = node => node?.textContent.replace(/\s+/g, ' ').trim() ?? '';

test('multi-pendant switcher lists paired wearables and switches active unit without wiping the other', async () => {
  let pendants = [
    { address: '11111111-2222-3333-4444-555555555555', name: 'Omi', nickname: 'Office Omi', display_name: 'Office Omi', adapter_id: 'omi', active: true },
    { address: 'AAAAAAAA-BBBB-CCCC-DDDD-EEEEEEEEEEEE', name: 'Omi DevKit 2', nickname: 'Travel DevKit', display_name: 'Travel DevKit', adapter_id: 'omi', active: false },
  ];
  const switched = [];
  const w = await startPendant({
    answers: {
      'device.pendants.list': () => ({ pendants, active_id: pendants.find(p => p.active)?.address ?? null }),
      'device.pendants.switch': params => {
        switched.push(params.device_id);
        pendants = pendants.map(p => ({ ...p, active: p.address === params.device_id }));
        return { switched: true, active_id: params.device_id, pendants };
      },
    },
  });
  const host = w.mount('mountPendantSettings');
  await w.settle();
  const switcher = host.querySelector('[data-pendant-switcher]');
  assert.ok(switcher && !switcher.hidden, 'switcher is visible when 2+ wearables are paired');
  assert.match(text(switcher), /Office Omi/);
  assert.match(text(switcher), /Travel DevKit/);

  switcher.querySelector('[data-action="switch-wearable"]').click();
  await w.settle();
  assert.deepEqual(switched, ['AAAAAAAA-BBBB-CCCC-DDDD-EEEEEEEEEEEE']);
  assert.equal(pendants.length, 2);
});

test('buttonless wearable claim shows explicit UI confirm button wired to device.claim.confirm', async () => {
  const confirms = [];
  const w = await startPendant({
    answers: {
      'device.claim.confirm': params => { confirms.push(params); return { accepted: true, confirm: params.confirm }; },
    },
  });
  const host = w.mount('mountPendantSettings');
  w.core.pendant.push('claim_progress', {
    phase: 'confirming_ui',
    candidate_name: 'Limitless Pendant',
    candidate_address: '11111111-2222-3333-4444-5555559E7037',
    candidate_short_id: '9E7037',
    confirm_mode: 'explicit_pick',
    confirm_token: 'tok-abc',
  });
  await w.settle();
  const pairingEl = host.querySelector('[data-pairing-line="confirming_ui"]');
  assert.ok(pairingEl, 'confirming_ui status line rendered');
  assert.match(text(pairingEl), /9E7037/, 'distinguishing short ID shown for same-name buttonless pendants');
  const btn = host.querySelector('[data-action="confirm-ui-device"]');
  assert.ok(btn, 'Confirm this live-only device button appears');
  assert.match(text(btn), /Confirm this live-only device/);
  btn.click();
  await w.settle();
  assert.deepEqual(confirms, [{ confirm: true, token: 'tok-abc' }]);
});

test('Omi DevKit 2 displays calm live-capture-ready state without error alarm', async () => {
  const w = await startPendant();
  const host = w.mount('mountPendantSettings');
  await w.core.pendant.set({
    device: {
      claimed: true,
      id: 'AAAAAAAA-BBBB-CCCC-DDDD-EEEEEEEEEEEE',
      name: 'Omi DevKit 2',
      advertised_name: 'Omi DevKit 2',
      presence: 'connected',
      info: { model_number: 'Omi DevKit 2', firmware_revision: '2.0.10', hardware_revision: 'DK2', checked_at: '2026-12-03T18:00:00Z' },
    },
  });
  await w.settle();
  const notice = host.querySelector('[data-live-only-notice]');
  assert.ok(notice, 'live-only notice rendered for DevKit 2');
  assert.match(text(notice), /Live capture ready \(on-device storage sync not enabled for this model\/firmware\)/);

  const limitless = host.querySelector('[data-limitless-guide]');
  assert.ok(limitless, 'Limitless Pendant guidance rendered');
  assert.match(text(limitless), /Hardware verification required/);
  assert.match(text(limitless), /632de001/);
});
