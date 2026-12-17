// How the speakers feature names a speaker and says a length, in the window's language.
// `t` is the feature's translator.

// A speaker by its person's name, else by its number in its recording (SPK-2): "Speaker 3".
export function speakerName(speaker, t) {
  return speaker?.name ?? t('speaker', { number: speaker?.label ?? '?' });
}

// A talk time: whole seconds under a minute, else whole minutes ("42 s", "5 min").
export function talkTime(seconds, t) {
  const value = Math.max(0, Number(seconds) || 0);
  return value < 59.5 ? t('seconds', { count: Math.round(value) }) : t('minutes', { count: Math.round(value / 60) });
}

// When a recording was made, in the window's language: its date and its clock time.
export function recordedWhen(iso, locale, t) {
  const at = new Date(iso);
  if (Number.isNaN(at.getTime())) return '';
  const date = new Intl.DateTimeFormat(locale, { weekday: 'short', day: 'numeric', month: 'short' }).format(at);
  const time = new Intl.DateTimeFormat(locale, { hour: '2-digit', minute: '2-digit', hourCycle: 'h23' }).format(at);
  return t('recordedWhen', { date, time });
}

// What Undo reverts, by the kind the core names (core speakers/edits.py).
export function undoWords(kind, t) {
  switch (kind) {
    case 'name': return t('undoName');
    case 'unname': return t('undoUnname');
    case 'merge': return t('undoMerge');
    case 'move_turn': return t('undoMove');
    case 'dismiss': return t('undoDismiss');
    case 'suggestion': return t('undoAnswer');
    case 'auto_undo': return t('undoAutoUndo');
    case 'auto_keep': return t('undoAutoKeep');
    default: return t('undo');
  }
}
