// A recording's rows as the reader shows them: turns and notices (UI-6, LIB-4, SPK-4).
//
// `library.recording` gives `rows` in the published file's order: speech lines, each cut into
// `pieces` where the speaker changes, and the seven non-speech rows (`paused`, `source`,
// `marked`, `quarantined`, `discarded`, `failed`, `incomplete`). A turn is a run of pieces by
// one speaker, by the plain-text export's rule (core export_service.py `_turns`), so the
// reader, Copy transcript and the reading copy agree:
//
// * pieces of one speaker in a row join; with no speaker anywhere in the recording, each line
//   is a turn of its own with no name; in a recording with speakers, pieces nobody holds go
//   under the unknown speaker (`UNKNOWN`);
// * a gap ends a turn (a pause, a source switch, a part withheld, failed or cut short), and
//   shows as a notice between turns; a marker does not end it, and shows inside the turn;
// * a piece with no words is left out.
//
// A line is named `<segment_id>:<start_s>`, its part and its start on the session clock
// (SPK-4): the route's line (`#/rec/<id>/<line>`) and each piece's `line` use that name.
// On a recording whose speakers are `ready`, a part where no line has a speaker (a part
// transcribed again after the speakers were labelled, L11 deferred row 9) gets a notice
// before its first turn (`no_speakers`; ruling R34-1: derived from the rows, no core field).

export const UNKNOWN = Object.freeze({ id: null, label: null, name: null, person_id: null });

const oneLine = text => String(text ?? '').split(/\s+/).filter(Boolean).join(' ');
const keyOf = speaker => (speaker ? speaker.id : null);

export function lineKey({ segment_id, start_s }) {
  return `${segment_id}:${start_s}`;
}

export function parseLineKey(text) {
  const match = /^(\d+):(\d+(?:\.\d+)?)$/.exec(String(text ?? ''));
  return match ? { segment_id: Number(match[1]), start_s: Number(match[2]) } : null;
}

const lines = rows => (rows ?? []).filter(row => row.type === 'line');

export function unlabelledParts(recording) {
  const parts = new Set();
  if (recording?.speakers_status !== 'ready') return parts;
  const held = new Map();
  for (const row of lines(recording.rows)) {
    const any = (row.pieces ?? []).some(piece => piece.speaker);
    held.set(row.segment_id, (held.get(row.segment_id) ?? false) || any);
  }
  if (![...held.values()].some(Boolean)) return parts;
  for (const [segment, any] of held) if (!any) parts.add(segment);
  return parts;
}

// `unlabelled`: the parts to announce (unlabelledParts). Each turn is `{ kind: 'turn',
// speaker, start_s, end_s, items }`, an item a piece (`{ kind: 'piece', line, segment_id,
// start_s, end_s, text, speaker }`) or a marker (`{ kind: 'notice', row }`); a speaker is
// the row's reference (`id`, `label`, `name`, `person_id`), UNKNOWN, or null when the
// recording has no speakers; a turn of one line also has that line's `segment_id`. Each notice
// between turns is `{ kind: 'notice', row }`.
export function blocksOf(rows, { unlabelled = new Set() } = {}) {
  const labelled = lines(rows).some(row => (row.pieces ?? []).some(piece => piece.speaker));
  const blocks = [];
  const announced = new Set();
  let joinable = false;
  for (const row of rows ?? []) {
    if (row.type !== 'line') {
      const last = blocks[blocks.length - 1];
      if (row.type === 'marked' && joinable && last?.kind === 'turn') last.items.push({ kind: 'notice', row });
      else { blocks.push({ kind: 'notice', row }); joinable = false; }
      continue;
    }
    for (const piece of row.pieces ?? []) {
      const text = oneLine(piece.text);
      if (!text) continue;
      if (unlabelled.has(piece.segment_id) && !announced.has(piece.segment_id)) {
        announced.add(piece.segment_id);
        blocks.push({ kind: 'notice', row: { type: 'no_speakers', segment_id: piece.segment_id } });
        joinable = false;
      }
      const item = { kind: 'piece', line: lineKey(row), segment_id: piece.segment_id, start_s: piece.start_s, end_s: piece.end_s, text, speaker: piece.speaker ?? null };
      const last = blocks[blocks.length - 1];
      if (joinable && labelled && keyOf(last.speaker) === keyOf(piece.speaker)) {
        last.items.push(item);
        last.end_s = piece.end_s;
      } else {
        blocks.push({ kind: 'turn', speaker: piece.speaker ?? (labelled ? UNKNOWN : null), start_s: piece.start_s, end_s: piece.end_s, items: [item] });
      }
      joinable = true;
    }
  }
  for (const block of blocks.filter(one => one.kind === 'turn')) {
    const pieces = block.items.filter(item => item.kind === 'piece');
    if (new Set(pieces.map(item => item.line)).size === 1) block.segment_id = pieces[0].segment_id;
  }
  return blocks;
}

export const turnText = turn => turn.items.filter(item => item.kind === 'piece').map(item => item.text).join(' ');

// Copy transcript (UI-7): every turn, speech only, each under its speaker's name when the
// recording has speakers, a blank line between turns. `label(speaker)` gives the name.
export function copyText(blocks, { label }) {
  const turns = blocks.filter(block => block.kind === 'turn');
  return `${turns.map(turn => [turn.speaker ? label(turn.speaker) : null, turnText(turn)].filter(Boolean).join('\n')).join('\n\n')}\n`;
}
