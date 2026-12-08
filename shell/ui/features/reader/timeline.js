// A recording's kept audio as one timeline (AUD-3, SAT-9): the parts' files played in order on
// the session clock the transcript's lines use (`library.audio`: each file's `start_s` and
// `duration_s` on that clock, and the recording's `duration_s`). A part with no kept file keeps
// its place on the clock and has no sound: the timeline goes on to the next file.
//
// Two audio elements are used in turn: one plays, the other has the next file loaded already,
// so the next file starts at once at a file's end. (The A-4 test heard a gap of 165 to 557 ms
// when the next file was loaded only at the end of the last.) The first file is loaded on
// open, not on the first play, which in a new window took up to 941 ms in that test; the
// first play is timed (`firstPlayMs`, from the request to the sound starting), as AUD-3's
// 1 second is measured on it.
//
//   createTimeline({ files, duration_s, url, makeAudio, now, onChange })
//     url(path)      the asset protocol's URL of a kept file (the shell's convertFileSrc)
//     makeAudio()    a new audio element; now() a clock in milliseconds
//     onChange(state) after every change of state():
//       { playing, position (seconds, session clock), duration, rate, error, firstPlayMs }
//   play(), pause(), toggle(), seek(seconds), skip(seconds), setRate(rate), destroy()
//
// `error` is 'unplayable' when a file cannot be played (a refused play, an element's error):
// the asset protocol refusing a file reaches the page only as that error (L15 deferred row 3).
// A play interrupted before its sound starts (a pause, or a new source loaded by a seek) is
// rejected with an AbortError, as the HTML standard says; that is not an error. A late
// rejection from a replaced slot or file (or after destroy()) is also let go.
// After destroy() the timeline reports nothing more and loads nothing: an event its elements
// still deliver (one queued before they were paused and emptied) is let go.

export function createTimeline({ files: given, duration_s, url, makeAudio, now = () => Date.now(), onChange = () => {} }) {
  const files = [...given].sort((a, b) => a.start_s - b.start_s);
  const end = Math.max(Number(duration_s) || 0, ...files.map(f => f.start_s + f.duration_s));
  const state = { playing: false, position: 0, duration: end, rate: 1, error: null, firstPlayMs: undefined };
  const elements = [makeAudio(), makeAudio()].map(element => ({ element, file: -1 }));
  let active = elements[0];
  let asked = null;   // when the first play was asked for
  let destroyed = false;
  let playToken = 0;
  const changed = () => { if (!destroyed) onChange({ ...state }); };

  const spare = () => (active === elements[0] ? elements[1] : elements[0]);
  function put(slot, index) {
    if (slot.file === index) return;
    slot.file = index;
    if (slot === active) playToken += 1;
    if (index < 0) { slot.element.removeAttribute('src'); slot.element.load(); return; }
    slot.element.preload = 'auto';
    slot.element.src = url(files[index].path);
    slot.element.defaultPlaybackRate = state.rate;
    slot.element.playbackRate = state.rate;
    slot.element.load();
  }
  function ahead() { put(spare(), active.file + 1 < files.length ? active.file + 1 : -1); }

  // The file that holds `seconds`, else the next one after it (a stretch with no file); -1 at the end.
  function locate(seconds) {
    const holding = files.findIndex(f => seconds >= f.start_s && seconds < f.start_s + f.duration_s);
    return holding >= 0 ? holding : files.findIndex(f => f.start_s > seconds);
  }

  function start() {
    const slot = active;
    const file = slot.file;
    const token = ++playToken;
    slot.element.play().catch(error => {
      if (error?.name === 'AbortError') return;
      if (destroyed || slot !== active || slot.file !== file || token !== playToken) return;
      fail(slot);
    });
  }
  function fail(slot = active) {
    if (destroyed || slot !== active) return;
    state.playing = false;
    state.error = 'unplayable';
    slot.element.pause();
    changed();
  }
  function finish() {
    state.playing = false;
    state.position = end;
    active.element.pause();
    changed();
  }

  function seek(seconds) {
    const at = Math.min(end, Math.max(0, Number(seconds) || 0));
    const index = locate(at);
    if (index < 0) { finish(); return; }
    const file = files[index];
    const offset = Math.max(0, at - file.start_s);
    if (active.file !== index) {
      if (spare().file === index) active = spare();
      else put(active, index);
      active.element.currentTime = offset;
      spare().element.pause();
      ahead();
    } else {
      active.element.currentTime = offset;
    }
    state.position = file.start_s + offset;
    if (state.playing) start();
    changed();
  }

  function next() {
    const index = active.file + 1;
    if (index >= files.length) { finish(); return; }
    const previous = active;
    active = spare();
    if (active.file !== index) put(active, index);
    active.element.currentTime = 0;
    state.position = files[index].start_s;
    if (state.playing) start();
    previous.element.pause();
    ahead();
    changed();
  }

  for (const slot of elements) {
    const { element } = slot;
    element.addEventListener('timeupdate', () => {
      if (destroyed || slot !== active || slot.file < 0) return;
      state.position = files[slot.file].start_s + element.currentTime;
      changed();
    });
    element.addEventListener('playing', () => {
      if (destroyed || slot !== active) return;
      if (asked !== null && state.firstPlayMs === undefined) state.firstPlayMs = now() - asked;
      changed();
    });
    element.addEventListener('ended', () => { if (!destroyed && slot === active) next(); });
    element.addEventListener('error', () => { if (!destroyed && slot === active && slot.file >= 0) fail(slot); });
  }

  put(active, files.length ? 0 : -1);
  ahead();

  const timeline = {
    state: () => ({ ...state }),
    play() {
      if (!files.length) return;
      if (state.firstPlayMs === undefined) asked = now();
      state.error = null;
      if (state.position >= end) { state.playing = true; seek(0); return; }
      state.playing = true;
      start();
      changed();
    },
    pause() {
      state.playing = false;
      active.element.pause();
      changed();
    },
    toggle() { if (state.playing) timeline.pause(); else timeline.play(); },
    seek,
    skip: seconds => seek(state.position + seconds),
    setRate(rate) {
      state.rate = rate;
      for (const { element } of elements) { element.defaultPlaybackRate = rate; element.playbackRate = rate; }
      changed();
    },
    destroy() {
      destroyed = true;
      state.playing = false;
      for (const slot of elements) { slot.element.pause(); put(slot, -1); }
    },
  };
  return timeline;
}
