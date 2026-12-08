// Transcription (UI-13, MOD-4): the models, installed or not, and their download. There is one
// speech model and no picker (C6); the two speaker models label who spoke (MOD-7). The list is
// models.js, which first-run setup's model step shows too (`mountModelStep`).
import { mountModels } from './models.js';

export function mountTranscription(body, ctx) {
  const { t, h } = ctx;
  body.append(h('p', { class: 'setting-help section-lead' }, t('transcriptionLead')));
  const host = h('div', {});
  body.append(host);
  return mountModels(host, ctx);
}
