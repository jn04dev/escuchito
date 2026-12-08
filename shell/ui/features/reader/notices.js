// The words for a non-speech row (LIB-4, SAT-33): `noticeOf(row, t)` gives `{ label, detail }`
// in the app's language, from the row's type and fields, not from the published file's English
// marker text. A reason the core wrote (why a part was withheld or cut short) is the core's own
// free text and stays as written. A type this build does not know shows the published text.
//
//   paused        a gap of more than a minute between two parts
//   source        the next part came from another source
//   marked        a marker the user added, at its wall-clock time
//   quarantined   a part set aside by the junk gate (FR-61), its reason, length and audio
//   discarded     a part discarded, the same
//   failed        a part that could not be transcribed (its audio is kept: Retry)
//   incomplete    a part known to be short of what was recorded, and why (FR-60)
//   no_speakers   (the reader's own) a part where no line has a speaker, on a recording
//                 whose speakers are labelled (turns.js `unlabelledParts`)

function sourceWords(source, t) {
  switch (source) {
    case 'omi': return t('sourceOmi');
    case 'omi_offline': return t('sourceOffline');
    case 'mic': return t('sourceMic');
    case 'file': return t('sourceFile');
    default: return null;
  }
}

function length(seconds, t) {
  const value = Number(seconds);
  if (!value) return null;
  return t('seconds', { seconds: value < 1 ? value.toFixed(1) : Math.round(value) });
}

function withheld(row, t, label, audio) {
  return { label, detail: [row.reason, length(row.duration_s, t), audio].filter(Boolean).join(' · ') };
}

export function noticeOf(row, t) {
  switch (row.type) {
    case 'paused': return { label: t('paused') };
    case 'source': return { label: sourceWords(row.source, t) ?? row.text };
    case 'marked': {
      const time = /T(\d{2}:\d{2}:\d{2})/.exec(String(row.wall_clock ?? ''))?.[1];
      return { label: time ? t('marker', { time }) : row.text };
    }
    case 'quarantined': return withheld(row, t, t('quarantined'), row.retained ? t('quarantinedKept') : t('quarantinedGone'));
    case 'discarded': return withheld(row, t, t('discarded'), row.retained ? t('discardedKept') : t('discardedGone'));
    case 'failed': return { label: t('failed') };
    case 'incomplete': return { label: t('incomplete'), detail: row.reason || null };
    case 'no_speakers': return { label: t('noSpeakersPart') };
    default: return { label: row.text ?? '' };
  }
}
