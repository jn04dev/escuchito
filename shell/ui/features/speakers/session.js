// What the speakers feature keeps per window, that is per shell context `app`: the clip player
// and its buttons (clip.js), and the window's one speaker Undo.
//
// THE UNDO (SPK-7). As the core keeps it (core speakers/edits.py): one for the app, the last
// speaker edit, of whichever recording; the next edit replaces it; Undo, the reader closing
// that recording, and deleting a person or every saved voice end it. `speakerEdit` makes an
// edit and keeps what the core says Undo would revert (its answer's `undo`); `undoLast` reverts
// it. The window watches the route: when the reader leaves a recording (another recording, or
// no reader), the core is told (`speakers.undo` with `closed: true`), so its Undo ends there.
// Every mount of this feature hears each change through `watchEdits`.
const sessions = new WeakMap();

export function sessionFor(app) {
  if (!sessions.has(app)) {
    const session = { player: null, clipButtons: new Map(), undo: null, watchers: new Set(), open: null, views: new Map() };
    sessions.set(app, session);
    session.open = openRecording(app.router.current());
    app.router.on(route => {
      const was = session.open;
      session.open = openRecording(route);
      if (was !== null && was !== session.open) closed(app, session, was);
    });
  }
  return sessions.get(app);
}

const openRecording = route => (route?.name === 'reader' ? route.id : null);

function tell(session) {
  for (const watcher of [...session.watchers]) watcher(session.undo);
}

// The reader keeps a closed recording's layer in the document, hidden, so its row's clip buttons
// are still there: a clip of that recording stops here, as its Stop can no longer be seen.
function closed(app, session, id) {
  app.rpc.call('speakers.undo', { session_id: id, closed: true }).catch(() => {});
  const playing = session.player?.playing() ?? null;
  if (playing !== null && session.views.get(id)?.speakers?.some(s => s.clip === playing)) session.player.stop();
  if (session.undo?.session_id === id) { session.undo = null; tell(session); }
}

// The newest read of a recording a speaker row shows (row.js keeps it), for the turn actions.
export const latestView = (app, id) => sessionFor(app).views.get(id) ?? null;
export function keepView(app, view) { sessionFor(app).views.set(view.id, view); }
export function dropView(app, id) { sessionFor(app).views.delete(id); }

// For the tests: a clip player in place of the window's audio (clip.js `createClipPlayer`).
export function setClipPlayer(app, player) {
  sessionFor(app).player = player;
}

// `fn(undo)` after every edit, Undo or end of Undo this window makes; returns an unsubscribe.
export function watchEdits(app, fn) {
  const session = sessionFor(app);
  session.watchers.add(fn);
  return () => session.watchers.delete(fn);
}

// The Undo the window holds: `{ session_id, kind }`, or null.
export const lastUndo = app => sessionFor(app).undo;

// One speaker edit through the shell (a refusal shows as its toast, W33): the core's answer,
// or null when it did not take the edit.
export async function speakerEdit(app, method, params) {
  const session = sessionFor(app);
  let answer;
  try { answer = await app.call(method, params); } catch { return null; }
  session.undo = answer?.undo ? { session_id: answer.session_id, kind: answer.undo } : session.undo;
  tell(session);
  return answer;
}

// Reverts the last edit if it is of `sessionId`: true when the core undid it. A refusal (the
// recording changed since, say) shows as the shell's toast and ends the Undo all the same.
export async function undoLast(app, sessionId) {
  const session = sessionFor(app);
  let done = true;
  try { await app.call('speakers.undo', { session_id: sessionId }); } catch { done = false; }
  if (session.undo?.session_id === sessionId) session.undo = null;
  tell(session);
  return done;
}

// After a change that ends every Undo in the core (people.delete, people.delete_voiceprints).
export function undoEnded(app) {
  const session = sessionFor(app);
  session.undo = null;
  tell(session);
}
