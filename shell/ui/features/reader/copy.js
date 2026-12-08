// Copying out of the reader (UI-7).
//
// * `cleanText(root)`: what a hand selection copies. The browser would copy every word shown
//   in the selection, the turns' times, the buttons' labels and the speaker controls with
//   them; the reader copies the words only. `root` is the selection's contents (a range's
//   `cloneContents()`), or any node: its text, without buttons, fields, icons, a turn's time or
//   its speaker controls (`[data-turn-actions]`), a line break at each block (a turn's name
//   is a line, its words the next), a blank line between turns, runs of spaces made one.
//   Nothing in the reader stops text being selected: no rule sets user-select to none.
// * `writeClipboard(env, doc, text)`: the clipboard API, else the older copy command through a
//   hidden text area; resolves true when the text was put on the clipboard.

const SKIP = 'button, select, input, textarea, svg, .turn-time, [data-turn-actions]';
const BLOCKS = new Set(['p', 'div', 'h1', 'h2', 'h3', 'section', 'article', 'header', 'details', 'summary', 'li']);

export function cleanText(root) {
  const lines = [];
  let line = '';
  const flush = () => {
    const words = line.split(/\s+/).filter(Boolean).join(' ');
    if (words) lines.push(words);
    line = '';
  };
  const walk = node => {
    if (!node.localName && typeof node.data === 'string') { line += node.data; return; }
    if (node.localName && node.matches?.(SKIP)) return;
    const block = BLOCKS.has(node.localName);
    if (block) flush();
    if (node.classList?.contains('turn') && lines.length) lines.push('');
    for (const child of node.childNodes ?? []) walk(child);
    if (block) flush();
  };
  walk(root);
  flush();
  return lines.join('\n').replace(/\n{3,}/g, '\n\n').trim();
}

export async function writeClipboard(env, doc, text) {
  const clipboard = env.navigator?.clipboard;
  if (typeof clipboard?.writeText === 'function') {
    try {
      await clipboard.writeText(text);
      return true;
    } catch { /* refused: try the older command */ }
  }
  if (typeof doc.execCommand !== 'function') return false;
  const area = doc.createElement('textarea');
  area.value = text;
  area.setAttribute('readonly', '');
  area.setAttribute('aria-hidden', 'true');
  area.className = 'reader-clipboard';
  doc.body.append(area);
  area.select?.();
  let done = false;
  try { done = doc.execCommand('copy'); } catch { done = false; }
  area.remove();
  return done;
}
