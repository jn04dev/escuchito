import test from 'node:test';
import assert from 'node:assert/strict';
import { openReader } from './test-kit.mjs';

test('a turn with no speaker (a recording with none) is drawn as a plain line; one with a speaker is not', async () => {
  const plain = await openReader({ hash: '#/rec/190' });
  const turns = [...plain.reader.querySelectorAll('.turn')];
  assert.ok(turns.length > 0 && turns.every(turn => turn.classList.contains('turn-plain')));
  const named = await openReader({ hash: '#/rec/101' });
  assert.ok([...named.reader.querySelectorAll('.turn')].every(turn => !turn.classList.contains('turn-plain')));
});
