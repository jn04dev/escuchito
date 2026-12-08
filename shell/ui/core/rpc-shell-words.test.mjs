// Every error text the native shell (`src-tauri/src/main.rs`, L15's file) can hand the front
// end must be placed: either the classifier in rpc.js reads it as a stopped core (W12), or it
// is listed below as a refusal by design (W33). A new text in main.rs fails this test until
// it is placed. Texts the shell builds at run time from an OS error (`e.to_string()`) carry
// no fixed words and cannot be placed here (deferred row 7).
import test from 'node:test';
import assert from 'node:assert/strict';
import fs from 'node:fs';
import { isStoppedMessage } from './rpc.js';

const MAIN_RS = new URL('../../src-tauri/src/main.rs', import.meta.url);

// The core, or the shell for one call, answering "no": the core is still there.
const REFUSALS = new Map([
  ['Core request failed', 'the core sent an error frame without a message'],
  ['The core did not respond in time. Check Health Check before retrying.', 'a slow answer; the core may still be running'],
  ['Invalid response from the transcription core', 'one bad line from the core (core-error); the reader goes on'],
  ['Choose WAV, MP3, M4A, FLAC, Ogg/Opus or AIFF audio files.', 'choose_files: a file of the wrong kind'],
  ['This local file or folder no longer exists', 'reveal_path'],
  ['The file manager could not open this location', 'reveal_path'],
]);

// The forms main.rs uses to hand back fixed words: Err("..."), Err(format!("...")),
// map_err(|e| format!("...")), ok_or("..."), ok_or_else(|| "..."), unwrap_or("...") inside an
// error, and emit("core-error", "...").
const FORMS = [
  /\bErr\(\s*(?:format!\(\s*)?"((?:[^"\\]|\\.)*)"/g,
  /\bmap_err\(\s*\|\w+\|\s*format!\(\s*"((?:[^"\\]|\\.)*)"/g,
  /\bok_or\(\s*"((?:[^"\\]|\\.)*)"/g,
  /\bok_or_else\(\s*\|\|\s*"((?:[^"\\]|\\.)*)"/g,
  /\bunwrap_or\(\s*"((?:[^"\\]|\\.)*)"\s*\)\s*\.to_string\(\)\s*\)/g,
  /\bemit\(\s*"core-error"\s*,\s*"((?:[^"\\]|\\.)*)"/g,
];

function shellWords() {
  const source = fs.readFileSync(MAIN_RS, 'utf8').split('#[cfg(test)]')[0];
  const words = new Set();
  for (const form of FORMS) for (const match of source.matchAll(form)) words.add(match[1]);
  return { source, words: [...words] };
}

// A format string's {placeholder} becomes sample text, as the OS error would fill it.
const filled = text => text.replace(/\{[^}]*\}/g, 'No such file or directory (os error 2)');

test('the reader of main.rs finds the shell\'s words in every form it uses', () => {
  const { source, words } = shellWords();
  for (const known of ['The bundled transcription core is missing. Reinstall Escuchito.', 'Could not start transcription core: {e}', 'Core stdout is unavailable', 'Core is closed', 'Core request failed'])
    assert.ok(words.includes(known), known);
  // Every line that builds an error from a literal yields at least one text.
  const lines = source.split('\n').filter(line => /\bErr\(|\bok_or|\bmap_err\(\s*\|\w+\|\s*format!|"core-error"\s*,\s*"/.test(line) && /"[^"]+"/.test(line.replace(/"core-error"/, '')));
  for (const line of lines) assert.ok(words.some(word => line.includes(`"${word}"`)), `no text read from: ${line.trim()}`);
});

test('every text main.rs hands back is placed: a stopped core, or a refusal by design', () => {
  const unplaced = [];
  for (const words of shellWords().words) {
    const stopped = isStoppedMessage(filled(words));
    const refusal = REFUSALS.has(words);
    if (stopped === refusal) unplaced.push(`${stopped ? 'both stopped and listed as a refusal' : 'not placed'}: ${words}`);
  }
  assert.deepEqual(unplaced, []);
});

test('every refusal listed here is still a text of main.rs', () => {
  const { words } = shellWords();
  assert.deepEqual([...REFUSALS.keys()].filter(text => !words.includes(text)), []);
});
