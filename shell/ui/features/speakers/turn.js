// One turn's speaker action in the reader (SPK-7): move this turn to another speaker of its
// recording. `turn` is what the reader shows as one turn: a row of library.recording, a piece
// of one, or a run of rows, as long as it carries `start_s` and `end_s` on the session clock
// and its `speaker`. Exactly that stretch moves (speakers.move_turn by session, speaker and
// times; the core cuts a turn where the stretch begins or ends). The speakers offered, and the
// turn's own, are those of the newest read of the recording (session.js `latestView`), so an
// edit made since in the row is followed.
import { latestView, speakerEdit } from './session.js';
import { svgIcon } from '../../ui/dom.js';
import { speakerName } from './words.js';

export function mountTurnActions(host, app, recording, turn) {
  const t = app.i18n.forModule('speakers');
  const current = () => latestView(app, recording.id) ?? recording;
  // The speaker that holds the turn now, in the newest read (a merge moves it to the speaker
  // merged into): the line's main speaker when the turn is the whole line; the speaker of the
  // line's piece the turn is (a line of two speakers has a piece for each); for a run of rows,
  // the speaker of the line it starts with; else the turn's own.
  const holder = view => {
    const lines = (view.rows ?? []).filter(row => row.type === 'line' && (turn?.segment_id == null || row.segment_id === turn.segment_id));
    const line = lines.find(row => row.start_s <= turn?.start_s && row.end_s >= turn?.end_s);
    if (line && line.start_s === turn.start_s && line.end_s === turn.end_s) return line.speaker ?? null;
    const piece = line?.pieces?.find(one => one.start_s === turn.start_s && one.end_s === turn.end_s);
    if (piece) return piece.speaker ?? null;
    const first = line ? null : lines.find(row => row.start_s === turn?.start_s);
    return first?.speaker ?? turn?.speaker ?? null;
  };
  const targets = view => view.speakers.filter(s => s.id !== holder(view)?.id);
  const view = current();
  if (view.deleted || !turn?.speaker || targets(view).length === 0) {
    host.replaceChildren();
    return { unmount() {} };
  }
  const who = speakerName(turn.speaker, t);
  const button = app.h('button', {
    type: 'button', class: 'icon-button turn-move', 'aria-haspopup': 'menu', 'aria-expanded': 'false',
    'aria-label': t('moveTurn', { speaker: who }), title: t('moveTurn', { speaker: who }),
    on: { click: open },
  }, svgIcon(app.doc, 'move'));

  function open() {
    const now = current();
    const from = holder(now);
    const items = targets(now).map(s => ({ id: `to:${s.id}`, label: t('moveTo', { speaker: speakerName(s, t) }) }));
    if (!from || !items.length) return;
    app.menu({
      anchor: button, label: t('moveTurn', { speaker: speakerName(from, t) }), items,
      // The reader draws its turns again once the move lands, which takes this button away:
      // the keyboard goes to the row's Undo of the move first.
      async onSelect(id) {
        const done = await speakerEdit(app, 'speakers.move_turn', {
          session_id: now.id, speaker_id: from.id, start_s: turn.start_s, end_s: turn.end_s, to_speaker_id: Number(id.slice(3)),
        });
        if (done) app.doc.querySelector(`.speaker-row[data-recording-id="${now.id}"] .speaker-undo`)?.focus();
      },
    });
  }

  host.replaceChildren(button);
  return { unmount() { button.remove(); } };
}
