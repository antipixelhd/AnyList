import assert from 'node:assert/strict';
import test from 'node:test';
import { createStatisticsArtwork, statisticsArtwork } from '../src/lib/stats-artwork.ts';

function fixture() {
  const children = [];
  const document = {
    defaultView: { matchMedia: () => ({ matches: true }) },
    createElement(tag) {
      return Object.assign(new EventTarget(), {
        tag, ownerDocument: document, dataset: {}, complete: false, naturalWidth: 0,
        setAttribute(name, value) { this[name] = value; },
        getAttribute(name) { return this[name] ?? null; },
        remove() { const at = children.indexOf(this); if (at >= 0) children.splice(at, 1); },
      });
    },
  };
  const slot = {
    ownerDocument: document, isConnected: true,
    querySelectorAll: () => [],
    querySelector(selector) {
      return children.find(child => selector.startsWith('img')
        ? child.tag === 'img' && !('statsArtworkPending' in child.dataset)
        : child.tag === 'span');
    },
    prepend(child) { child.remove(); children.unshift(child); },
  };
  const controller = new AbortController();
  return { children, document, slot, controller, artwork: createStatisticsArtwork(controller.signal) };
}

test('adopts a matching server poster and keeps it until a changed image decodes', async () => {
  const { children, document, slot, controller, artwork } = fixture();
  const existing = Object.assign(document.createElement('img'), statisticsArtwork('/one.jpg'), {
    complete: true, naturalWidth: 185,
  });
  slot.prepend(existing);
  artwork(slot, '/one.jpg', 'One');
  artwork(slot, '/one.jpg', 'One again');
  assert.deepEqual(children, [existing]);

  artwork(slot, '/two.jpg', 'Two');
  const [candidate] = children;
  assert.deepEqual(children, [candidate, existing]);
  assert.ok('statsArtworkPending' in candidate.dataset);
  let decoded;
  candidate.decode = () => new Promise(resolve => { decoded = resolve; });
  candidate.dispatchEvent(new Event('load'));
  assert.deepEqual(children, [candidate, existing]);
  decoded();
  await Promise.resolve();
  assert.deepEqual(children, [candidate]);
  assert.ok(!('statsArtworkPending' in candidate.dataset));
  controller.abort();
  assert.deepEqual(children, [candidate]);
});

test('discards superseded pending artwork and advances to the next source on failure', () => {
  const { children, slot, controller, artwork } = fixture();
  artwork(slot, '/obsolete.jpg', 'Title');
  const obsolete = children[0];
  artwork(slot, ['/missing.jpg', '/fallback.jpg'], 'Title');
  assert.ok(!children.includes(obsolete));
  children[0].dispatchEvent(new Event('error'));
  assert.equal(children[0].src, statisticsArtwork('/fallback.jpg').src);
  controller.abort();
  assert.equal(children[0].tag, 'span');
});

test('releasing a removed slot cancels pending lazy artwork without stopping the view', () => {
  const { children, slot, controller, artwork } = fixture();
  artwork(slot, '/offscreen.jpg', 'Offscreen');
  const pending = children[0];
  artwork.release({ querySelectorAll: () => [slot] });
  pending.dispatchEvent(new Event('load'));
  assert.ok(!children.includes(pending));
  assert.equal(controller.signal.aborted, false);
  artwork(slot, '/offscreen.jpg', 'Offscreen');
  assert.equal(children[0].src, statisticsArtwork('/offscreen.jpg').src);
  controller.abort();
});
