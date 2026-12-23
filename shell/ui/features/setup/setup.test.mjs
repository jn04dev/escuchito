// First-run setup (UI-12, MOD-6), as the shell shows it: in place of the home while the core's
// settings say onboarding is not complete.
import test from 'node:test';
import assert from 'node:assert/strict';
import { needsSetup } from './setup.js';

test('setup is needed while the core says onboarding is not complete, and only then', () => {
  assert.equal(needsSetup({ onboarding_complete: false }), true);
  assert.equal(needsSetup({ onboarding_complete: true }), false);
  // Settings that do not say (a status with no settings) never hide the home.
  assert.equal(needsSetup({}), false);
  assert.equal(needsSetup(null), false);
});

test('the real setup page embeds what the settings and pendant features export, through the shell', async () => {
  const { startInFakeWindow } = await import('../../testing/shell-window.js');
  const setup = await import('./setup.js');
  const { doc, root } = await startInFakeWindow({ core: { state: ['onboarding'], settings: { consent_accepted: true, onboarding_step: 6 } }, overrides: { setup } });
  assert.equal(root.dataset.route, 'setup');
  const embed = doc.querySelector('[data-slot="page"] [data-embed="model-step"]');
  assert.ok(embed, 'the model step has its mount point');
  // settings.mountModelStep draws the catalogue's models there, under the models folder line.
  assert.deepEqual([...embed.querySelectorAll('[data-model]')].map(node => node.dataset.model),
    ['parakeet-ultra-Q8_0', 'Nemotron-3-Diarization-Q8_0', 'sherpa-onnx-pyannote-segmentation-3-0', '3dspeaker_speech_campplus_sv_zh_en_16k-common_advanced']);
  assert.match(embed.querySelector('.models-folder').textContent, /\/fake-core\/models/);
});
