// Setup (L22): first-run consent and setup with the model step, the one-time notice of 1.0.0,
// and Health Check (UI-12, MOD-6). The names and arguments below are the contract of plan 6.3.
//
//   needsSetup(settings)       true while first-run setup must show in place of the home
//                              (the shell asks on every status)
//   mountSetup(host, app)      the setup page, shown while needsSetup is true
//   mountHealth(host, app)     the Health Check page (#/health)
//   mountNotice(host, app)     mounted once at start, to show the one-time notice when due
//   checkConsent(app, words)   W16: false, with an error toast in the app's language, while
//                              the core's settings say consent is not given; for the record
//                              control and import (L21) to ask before start_capture or
//                              ingest_paths, as 0.2.10 did. True when given, or before the
//                              core has said (the core refuses on its own then). `words`,
//                              optional, is the toast's text in place of recordingNeedsConsent
//                              (import names itself: "importNeedsConsent").
//
// The setup page embeds two controls other features export: the pairing step
// (pendant.mountPairingStep, L21) and the model step (settings.mountModelStep, L20).
import { mountModelStep } from '../settings/settings.js';
import { mountPairingStep } from '../pendant/pendant.js';
import { renderSetup } from './setup-page.js';
import { renderNotice } from './notice.js';
import { renderHealth } from './health.js';

// The core's Settings always carry `onboarding_complete`; settings that do not say never hide
// the home.
export function needsSetup(settings) { return settings?.onboarding_complete === false; }
export function mountSetup(host, app) { return renderSetup(host, app, { modelStep: mountModelStep, pairingStep: mountPairingStep }); }
export function mountHealth(host, app) { return renderHealth(host, app); }
export function mountNotice(host, app) { return renderNotice(host, app); }

export function checkConsent(app, words) {
  const settings = app.state.settings();
  if (!settings || settings.consent_accepted !== false) return true;
  const t = app.i18n.forModule('setup');
  app.toast(words ?? t('recordingNeedsConsent'), { kind: 'error' });
  return false;
}
