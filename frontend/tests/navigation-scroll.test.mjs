import assert from 'node:assert/strict';
import test from 'node:test';
import {shouldAlignListLanding} from '../src/lib/navigation-scroll.ts';

test('list-tab alignment is limited to new pushed destinations', () => {
  assert.equal(shouldAlignListLanding('push', true), true);
  assert.equal(shouldAlignListLanding('push', true, '#list'), false);
  assert.equal(shouldAlignListLanding('traverse', true), false);
  assert.equal(shouldAlignListLanding('replace', true), false);
  assert.equal(shouldAlignListLanding('push', false), false);
});
