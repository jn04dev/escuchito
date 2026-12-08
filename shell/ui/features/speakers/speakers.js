// Speakers (L19): the speaker chips with clips, naming, merge, move a turn and Undo in the
// reader; People and Voices to name on the home screen (UI-6, SPK-6 to SPK-12). The names and
// arguments below are L16's contract (plan 6.3).
//
//   mountPeople(host, app)                          the main column's People
//   mountVoices(host, app)                          the main column's Voices to name
//   mountSpeakerRow(host, app, recording)           the reader's row of speaker chips
//   mountTurnActions(host, app, recording, turn)    one turn's speaker actions in the reader
// `recording` is library.recording's answer; `turn` one of its rows.
//
// WHAT THE READER CAN COUNT ON (the seam with L18):
// * The row: mount it once per recording opened, in the place the reader leaves above its
//   turns, and unmount it when that recording closes. It reads the recording again on every
//   `library_changed` and after its own edits, so the reader need not mount it again; a new
//   mount is harmless all the same (the new row takes the keyboard's place). When a recording
//   has no speaker chips the row says why in one plain line (SPK-1, SPK-13, L11 deferred row
//   8); it speaks of speakers only, so the reader's own SPK-13 line need speak only of the
//   player.
// * A turn's actions: mount one per turn the reader shows, beside it. `turn` needs `start_s`
//   and `end_s` on the session clock and its `speaker` ({ id, label, name }); a row, a piece of
//   one, or a run of rows the reader groups all do (give the run the first start and the last
//   end), and `segment_id` when it is one line. Exactly that stretch moves. The reader draws the
//   turn's speaker name itself, and draws its turns again on `library_changed`.
// * Undo: the row shows it. The window's one Undo ends when the route leaves the recording
//   (this feature tells the core, `speakers.undo` with `closed`), so the reader does nothing
//   for it.
//
// FOR SETTINGS (L20): `undoEnded(app)` ends the window's Undo. The core ends every speaker
// Undo when `people.delete_voiceprints` ("Delete all saved voices") is taken, so call it only
// after that call succeeds. A refused call (no `confirm`, or a failed change) leaves the core's
// Undo in place (core speakers/people_service.py, edits.py `ending`), so the window keeps it
// too. This differs from People: `people.delete` ends the Undo before it checks the person.
import { mountSpeakerRow } from './row.js';
import { mountTurnActions } from './turn.js';
import { mountVoices } from './queue.js';
import { mountPeople } from './people.js';
import { undoEnded } from './session.js';

export { mountPeople, mountSpeakerRow, mountTurnActions, mountVoices, undoEnded };
