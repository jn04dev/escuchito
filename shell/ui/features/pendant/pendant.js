// The pendant and recording (L21): the pendant's status and the Escuchito mark as the record
// control at the sidebar's foot, Check and Empty pendant, pairing, a second pendant,
// nicknames, import, the offers to switch source, and the core's pendant warnings (UI-10 to
// UI-12). The names and arguments below are the contract of plan 6.3.
//
//   mountPendantStatus(host, app)     the sidebar's foot: status and the record mark; it shows
//                                     the pendant Unavailable while app.state.coreStopped()
//   mountPendantSettings(host, app)   Settings' Pendant section embeds it
//   mountPairingStep(host, app)       first-run setup embeds it
import { pendantContext } from './context.js';
import { mountCard } from './card.js';
import { mountRecord } from './capture.js';
import { watchEmpty } from './empty.js';
import { mountImport } from './importing.js';
import { watchPairing } from './pairing.js';
import { mountSettingsPanel } from './settings.js';
import { mountWarnings } from './warnings.js';
import { mountStep } from './step.js';

// The feature's context for this window, with what it listens to started once.
function context(app) {
  const pendant = pendantContext(app);
  if (!pendant.local.started) {
    pendant.local.started = true;
    watchPairing(pendant);
    watchEmpty(pendant);
  }
  return pendant;
}

export function mountPendantStatus(host, app) {
  const pendant = context(app);
  const parts = [mountWarnings(host, pendant), mountCard(host, pendant), mountRecord(host, pendant), mountImport(host, pendant)];
  return { unmount() { for (const part of parts) part.unmount(); } };
}

export function mountPendantSettings(host, app) { return mountSettingsPanel(host, context(app)); }
export function mountPairingStep(host, app) { return mountStep(host, context(app)); }
