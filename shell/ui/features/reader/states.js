// The plain lines about a recording's audio, speakers and transcript, above its summary
// (SPK-13, AUD-2, UI-17). `stateLines(recording, t)` gives `[{ state, text }]` from the
// read model's `audio` (`state`: kept, pending, expired, failed, never or unreadable), its
// `speakers_reason` (why it has no speakers: no_audio, not_kept or expired), `unreadable` and
// `status`:
//
//   no_audio    it never had kept audio, so it has no player (SPK-13)
//   expired     its audio expired, so it has no player (SPK-13)
// Why a recording has no speakers is the speaker row's line (L19), so these speak of the
// player only; not_kept keeps AUD-2's words, "Speakers unavailable", as L09 deferred row 28 asks.
//   not_kept    the audio of one of its parts could not be kept (AUD-2), which the read
//               model says even when another part's audio plays (L09 deferred row 28)
//   pending     its audio is not kept yet
//   unreadable  its stored lines cannot be read (L10 deferred row 27)
//   working     it is still recording or being transcribed (status open or ended)
//   deleted     it is in Deleted (an edit of it is refused until it is restored)

export function stateLines(recording, t) {
  const lines = [];
  const add = (state, text) => lines.push({ state, text });
  const audio = recording.audio?.state;
  if (recording.deleted) add('deleted', t('stateDeleted'));
  if (recording.unreadable) add('unreadable', t('stateUnreadable'));
  if (recording.status === 'open' || recording.status === 'ended') add('working', t('stateWorking'));
  if (recording.speakers_reason === 'not_kept' || audio === 'failed') add('not_kept', recording.audio?.player ? t('stateNotKept') : t('stateNotKeptNoPlayer'));
  else if (recording.speakers_reason === 'no_audio' || audio === 'never') add('no_audio', t('stateNoAudio'));
  else if (audio === 'expired') add('expired', t('stateExpired'));
  else if (audio === 'pending') add('pending', t('statePending'));
  return lines;
}
