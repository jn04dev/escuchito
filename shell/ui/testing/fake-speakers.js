// The speaker half of the fake core: `speakers.*` and `people.*` (SPK-6 to SPK-12, SPK-16), in
// the shapes of core/escuchito_core/speakers/service.py and people_service.py, over the model
// of fake-library.js. Each edit answers with `session_id`, `speaker_id` and `undo` (the kind of
// edit Undo would revert) and moves the library's change mark (`library_changed`). As the
// core's (speakers/edits.py `Editor`), there is one Undo for the app: the last edit, of any
// recording, replaced by the next; Undo of another recording, or with none, is refused, and
// the reader closing the edited recording drops it. Every speaker an edit changes (its name,
// merge, dismissal or turns) loses its offer, and Undo puts the recording's speakers and turns
// back as they were, offers included. A suggestion is shown and answered only
// while the setting `suggest_names` is on (SPK-9), for an unnamed speaker merged into none whose
// person has a saved voice; an answer is an edit of its own kind. Voiceprints are only counted
// (a person's `voiceprints`, all of the current model, and `data.unnamed_voices`, those of voices
// without a name); deleting a person, or "Delete all saved
// voices", deletes theirs. An
// edit of a merged speaker or of a recording in Deleted is refused, as is a merge into a
// merged speaker; a merge takes along the speakers already merged into the one it moves.
import { refuse } from './fake-library.js';

export function createSpeakerService({ data, settings, recording, findSpeaker, person, changed }) {
  // edits.py:127 `self._undo = _Undo(sid, kind, ...)`: one for the app.
  let last = null;
  // edits.py:61-64 `whole`: an int that is not a bool.
  const whole = (value, what) => (Number.isInteger(value) ? value : refuse('Refused', `${what} must be a whole number`));
  // A person's id is never given again, a deleted one's included (people.py:67; the table's
  // AUTOINCREMENT, db/migrate_v6.py:37).
  let nextPerson = Math.max(0, ...data.people.map(p => p.id)) + 1;
  // edits.py:114-118 `_edit`: a merged speaker is not edited, nor a recording in Deleted.
  const editable = speakerId => {
    const found = findSpeaker(speakerId);
    if (found.speaker.merged_into) refuse('Refused', `speaker ${found.speaker.id} is merged into speaker ${found.speaker.merged_into}; edit that one`);
    if (found.r.deleted) refuse('Refused', `recording ${found.r.id} is in Deleted or the Trash; its speakers are not edited`);
    return found;
  };
  const voiceprints = p => p.voiceprints ?? 0;
  // voiceprints.py `saved_count`: every voice saved, with a name or without.
  const savedVoices = () => data.people.reduce((sum, p) => sum + voiceprints(p), data.unnamed_voices ?? 0);
  // people.py `listing`: a profile only while names are suggested; auto_match.py `maturity`. Each
  // of a person's voiceprints here is of a recording of its own.
  const known = p => {
    const n = settings().suggest_names ? voiceprints(p) : 0;
    return { maturity: n >= 10 ? 'mature' : n >= 3 ? 'growing' : n ? 'new' : null, profile_recordings: n || null };
  };
  // people.py:31-49 `clean` and `name_key`: a name is text, NFC, trimmed with each run of white
  // space (Python's) made one space, at most 200 characters, with no control character; people
  // match by the name case-folded (lower-cased here, which agrees but for a few letters like ß).
  const clean = name => {
    if (typeof name !== 'string') refuse('Refused', 'a name must be text');
    const text = name.normalize('NFC').split(/[\t\n\v\f\r\x1c-\x1f \x85\xa0\u1680\u2000-\u200a\u2028\u2029\u202f\u205f\u3000]+/u).filter(Boolean).join(' ');
    if (!text) refuse('Refused', 'a name must not be empty');
    if ([...text].length > 200) refuse('Refused', 'a name must be at most 200 characters');
    if (/\p{C}/u.test(text)) refuse('Refused', 'a name must not hold control characters');
    return text;
  };
  const nameKey = name => clean(name).toLowerCase().normalize('NFC');
  // suggest.py:53-73 `shown`: the offer of an unnamed speaker merged into none, while its person
  // has a voiceprint of the current model.
  const shown = s => {
    const p = s.suggestion && s.person_id == null && !s.merged_into ? person(s.suggestion.person_id) : null;
    return p && voiceprints(p) > 0 ? { person_id: p.id, name: p.name, score: s.suggestion.score, margin: s.suggestion.margin ?? null } : null;
  };
  // edits.py:132-134 `_set_person`: a name is the speaker's and every speaker's merged into it.
  const setPerson = (r, speaker, id) => { for (const s of r.speakers) if (s === speaker || s.merged_into === speaker.id) s.person_id = id; };
  // edit_state.py:13-29 `snapshot`: a recording's speakers (their talk included) and the
  // speaker of each line.
  const snapshot = r => ({
    speakers: r.speakers.map(s => ({ s, person_id: s.person_id, merged_into: s.merged_into, dismissed: s.dismissed, suggestion: s.suggestion, talk_s: s.talk_s, auto: s.auto })),
    lines: r.lines.map(line => [line, line.speaker_id]),
  });
  // edit_state.py:81-91 `talk`: the seconds the lines cover, overlaps counted once.
  const talk = lines => {
    let [total, end] = [0, null];
    for (const [start, stop] of lines.map(line => [line.start_s, line.end_s]).sort((a, b) => a[0] - b[0] || a[1] - b[1])) {
      if (end === null || start > end) { total += stop - start; end = stop; } else if (stop > end) { total += stop - end; end = stop; }
    }
    return Math.round(total * 1000) / 1000;
  };
  // edit_state.py:55-78 `settle`: a speaker whose turns changed (a merge, a turn moved) has its
  // talk measured again; one whose name, merge, dismissal or turns changed loses its offer.
  const settle = before => {
    for (const { s, person_id, merged_into, dismissed } of before.speakers) {
      const moved = before.lines.some(([line, id]) => (id === s.id) !== (line.speaker_id === s.id));
      if (moved) s.talk_s = talk(before.lines.map(([line]) => line).filter(line => line.speaker_id === s.id));
      if (moved || s.person_id !== person_id || s.merged_into !== merged_into || s.dismissed !== dismissed) {
        s.suggestion = null;
        s.auto = false;   // edit_state.py `settle`: the speaker's mark, auto-match included, is cleared
      }
    }
  };
  // edit_state.py:32-45 `restore`, for Undo.
  const restore = before => {
    for (const { s, ...was } of before.speakers) Object.assign(s, was);
    for (const [line, id] of before.lines) line.speaker_id = id;
  };
  // edits.py:110-130 `_edit`: `change(r, speaker)` runs as one edit of the speaker's recording,
  // which Undo can revert; a refusal leaves the recording and the last Undo as they were. Undo
  // also deletes a person the edit made (edits.py:285-286, people.py:130-140
  // `delete_if_unused`): no later edit named them, as it would have replaced this Undo.
  const edit = (speakerId, kind, change) => {
    const { r, speaker } = editable(speakerId);
    const before = snapshot(r);
    const known = new Set(data.people);
    const result = change(r, speaker);
    settle(before);
    const made = data.people.filter(p => !known.has(p));
    last = { session_id: r.id, kind, revert: () => {
      restore(before);
      for (const p of made) data.people.splice(data.people.indexOf(p), 1);
    } };
    changed();
    return { session_id: r.id, speaker_id: speaker.id, undo: kind, ...result };
  };

  // edits.py:139-140: exactly one of a typed name and a person, checked before the edit.
  const nameSpeaker = ({ speaker_id, name, person_id }) => ((name == null) === (person_id == null)
    ? refuse('Refused', 'give a name or a person_id, not both') : edit(speaker_id, 'name', (r, speaker) => {
    let target = person_id != null ? person(person_id) ?? refuse('Refused', 'that person no longer exists') : null;
    let created = false;
    if (!target) {
      const typed = clean(name);
      target = data.people.find(p => nameKey(p.name) === nameKey(typed));
      if (!target) {
        target = { id: nextPerson++, name: typed };
        data.people.push(target);
        created = true;
      }
    }
    setPerson(r, speaker, target.id);
    return { person_id: target.id, created };
  }));

  function queue(given) {
    // service.py:47-59 `_params` and `_count`, used at :155: an object or none; a value given,
    // null included, is a whole number in range.
    if (given != null && (typeof given !== 'object' || Array.isArray(given))) refuse('Refused', 'params must be an object');
    const p = given ?? {};
    const count = (key, fallback, low, high) => {
      const value = key in p ? p[key] : fallback;
      return Number.isInteger(value) && value >= low && value <= high ? value : refuse('Refused', `${key} must be a whole number from ${low} to ${high}`);
    };
    const [limit, offset] = [count('limit', 50, 1, 500), count('offset', 0, 0, 2 ** 31)];
    const voices = data.recordings.filter(r => !r.deleted && r.speakers_status === 'ready')
      .sort((a, b) => b.started_at.localeCompare(a.started_at))
      .flatMap(r => r.speakers.filter(s => !s.person_id && !s.dismissed && !s.merged_into).map(s => ({
        speaker_id: s.id, session_id: r.id, label: s.label, talk_s: s.talk_s, clip_path: s.clip, clip_at_s: s.clip_at_s,
        recorded_at: r.started_at,
        // service.py:80: the offer the app shows (`shown`), while the switch is on.
        suggestion: settings().suggest_names ? shown(s) : null,
      })));
    return { voices: voices.slice(offset, offset + limit), total: voices.length, next_offset: offset + limit < voices.length ? offset + limit : null };
  }

  function suggestion(given) {
    // service.py:173-174: an answer missing or null is a read.
    if (given?.answer == null) {
      // service.py:174-180: a whole number is asked for; a recording with no offers, or none
      // at all, answers an empty list.
      const id = whole(given?.session_id, 'session_id');
      const r = data.recordings.find(one => one.id === id);
      return { suggestions: settings().suggest_names && r ? r.speakers.filter(shown).map(s => ({ speaker_id: s.id, ...shown(s) })) : [] };
    }
    // service.py:181-186, then edits.py:238-252 `answer`: only the person offered is answered.
    if (given.answer !== 'yes' && given.answer !== 'not_them') refuse('Refused', 'answer must be "yes" or "not_them"');
    if (!settings().suggest_names) refuse('Refused', 'name suggestions are off');
    return edit(given.speaker_id, 'suggestion', (r, speaker) => {
      const target = person(whole(given.person_id, 'person_id')) ?? refuse('Refused', `no person ${given.person_id}`);
      // edits.py:245: only the offer the app shows (`shown`) is answered.
      if (shown(speaker)?.person_id !== target.id) {
        refuse('Refused', `no suggestion of person ${target.id} is offered for speaker ${speaker.id}`);
      }
      if (given.answer === 'yes') setPerson(r, speaker, target.id);
      speaker.suggestion = null;
      return { person_id: target.id, answer: given.answer };
    });
  }

  return {
    'speakers.queue': queue,
    'speakers.name': given => nameSpeaker(given ?? {}),
    'speakers.unname': given => edit(given?.speaker_id, 'unname', (r, speaker) => {
      // edits.py:154-155: a speaker with no name is not unnamed.
      if (speaker.person_id == null) refuse('Refused', `speaker ${speaker.id} has no name`);
      setPerson(r, speaker, null);
      return {};
    }),
    'speakers.merge': given => edit(given?.speaker_id, 'merge', (r, speaker) => {
      const into = r.speakers.find(s => s.id === given?.into_speaker_id && s !== speaker) ?? refuse('Refused', 'both speakers must be of one recording');
      // edits.py:168-169: never into a merged speaker.
      if (into.merged_into) refuse('Refused', `speaker ${into.id} is merged into speaker ${into.merged_into}; merge into that one`);
      const moved = r.lines.filter(line => line.speaker_id === speaker.id);
      // edits.py:170-175: the speaker and those merged into it join `into`; the result keeps the
      // name of `into`, or takes the speaker's when it has none, and all of `into`'s carry it
      // (`_set_person`).
      const person = into.person_id ?? speaker.person_id;
      for (const s of r.speakers) if (s === speaker || s.merged_into === speaker.id) s.merged_into = into.id;
      setPerson(r, into, person);
      for (const line of moved) line.speaker_id = into.id;
      return { into_speaker_id: into.id, person_id: person };
    }),
    'speakers.move_turn': given => {
      // edits.py:184-197, before the edit: the stretch of a speaker's turns in a recording, its
      // times seconds from 0, the end after the start. A `turn_id` names no turn here: no read
      // gives one, so the core would find none.
      const p = given ?? {};
      if (p.turn_id != null || [p.session_id, p.speaker_id, p.start_s, p.end_s].some(x => x == null)) refuse('Refused', 'give a turn_id, or a session_id, speaker_id, start_s and end_s');
      const sessionId = whole(p.session_id, 'session_id');
      const seconds = (value, what) => (typeof value === 'number' && Number.isFinite(value) && value >= 0 ? value : refuse('Refused', `${what} must be a number of seconds`));
      const [start, end] = [seconds(p.start_s, 'start_s'), seconds(p.end_s, 'end_s')];
      if (end <= start) refuse('Refused', 'end_s must be after start_s');
      return edit(p.speaker_id, 'move_turn', (r, speaker) => {
        // edits.py:200-202: only to another speaker of the recording, one merged into none.
        const { speaker: to } = findSpeaker(p.to_speaker_id);
        if (to === speaker || !r.speakers.includes(to) || to.merged_into) refuse('Refused', 'a turn moves only to another speaker of its recording that is merged into none');
        // edits.py:215-216: the speaker is of the recording named.
        if (sessionId !== r.id) refuse('Refused', `speaker ${speaker.id} is not of recording ${sessionId}`);
        const turn = r.lines.filter(line => line.speaker_id === speaker.id && line.start_s >= start && line.end_s <= end);
        if (!turn.length) refuse('Refused', `speaker ${speaker.id} has no turn there`);
        for (const line of turn) line.speaker_id = to.id;
        return { to_speaker_id: to.id };
      });
    },
    'speakers.undo': given => {
      // service.py:133-139, edits.py:254-294.
      const p = given ?? {};
      if (typeof p !== 'object' || Array.isArray(p)) refuse('Refused', 'params must be an object');
      const closed = 'closed' in p ? p.closed : false;
      if (typeof closed !== 'boolean') refuse('Refused', 'closed must be true or false');
      const id = whole(p.session_id, 'session_id');
      if (closed) {
        if (last?.session_id === id) last = null;
        return { closed: true };
      }
      if (!last || last.session_id !== id) refuse('Refused', `nothing to undo in recording ${id}`);
      if (recording(id, 'Refused').deleted) refuse('Refused', `recording ${id} is in Deleted or the Trash; its speakers are not edited`);
      const done = last;
      last = null;
      done.revert();
      changed();
      return { session_id: id, undone: done.kind };
    },
    'speakers.suggestion': suggestion,
    // service.py `auto`, edits.py `Editor.auto` (v1.3): answer an auto-matched speaker, Undo
    // (the name goes) or Keep (it stays, confirmed); refused for a speaker not auto-matched.
    'speakers.auto': given => {
      if (given?.answer !== 'undo' && given?.answer !== 'keep') refuse('Refused', 'answer must be "undo" or "keep"');
      return edit(given.speaker_id, given.answer === 'keep' ? 'auto_keep' : 'auto_undo', (r, speaker) => {
        if (!speaker.auto || speaker.person_id == null) refuse('Refused', `speaker ${speaker.id} is not auto-matched`);
        const personId = speaker.person_id;
        if (given.answer === 'undo') setPerson(r, speaker, null);
        speaker.auto = false;
        return { person_id: personId, answer: given.answer };
      });
    },
    'speakers.dismiss': given => edit(given?.speaker_id, 'dismiss', (r, speaker) => {
      // edits.py:232-233: a dismissed speaker is not dismissed again.
      if (speaker.dismissed) refuse('Refused', `speaker ${speaker.id} is already dismissed`);
      speaker.dismissed = true;
      return {};
    }),
    'speakers.retry': given => {
      const r = recording(given?.session_id, 'Refused');
      if (r.speakers_status !== 'failed') refuse('Refused', 'only failed speakers can be retried');
      r.speakers_status = 'pending';
      changed();
      return { session_id: r.id, status: 'pending' };
    },
    // people.py:82-83: by the case-folded name (compared as text, not by locale), then by id.
    'people.list': () => ({ people: [...data.people].sort((a, b) => {
      const [x, y] = [nameKey(a.name), nameKey(b.name)];
      return x < y ? -1 : x > y ? 1 : a.id - b.id;
    }).map(p => ({
      id: p.id, name: p.name, voiceprints: voiceprints(p), ...known(p),
      // people.py:76-84 `listing`: recordings outside Deleted where a speaker merged into none
      // names them.
      recordings: data.recordings.filter(r => !r.deleted && r.speakers.some(s => s.person_id === p.id && !s.merged_into)).length,
    })), saved_voices: savedVoices() }),
    'people.rename': given => {
      const p = person(given?.person_id) ?? refuse('Refused', 'that person no longer exists');
      const text = clean(given?.name);
      // people.py:103-105: refused when another person has the name.
      const other = data.people.find(one => one !== p && nameKey(one.name) === nameKey(text));
      if (other) refuse('Refused', `person ${other.id} already has that name`);
      p.name = text;
      changed();
      return { person_id: p.id };
    },
    'people.delete': given => {
      // people_service.py `delete`: the Undo ends before the person is checked, refused or not.
      last = null;
      const p = person(given?.person_id) ?? refuse('Refused', 'that person no longer exists');
      const speakers = data.recordings.flatMap(r => r.speakers).filter(s => s.person_id === p.id);
      for (const s of speakers) s.person_id = null;
      data.people.splice(data.people.indexOf(p), 1);
      const gone = voiceprints(p);
      changed();
      return { person_id: p.id, speakers: speakers.length, voiceprints: gone };
    },
    'people.delete_voiceprints': given => {
      if (given?.confirm !== true) refuse('Refused', '"Delete all saved voices" needs {"confirm": true}');
      // people_service.py: every voiceprint goes, Undo ends, and the change mark moves.
      const gone = savedVoices();
      for (const p of data.people) p.voiceprints = 0;
      data.unnamed_voices = 0;
      last = null;
      changed();
      return { voiceprints: gone };
    },
  };
}
