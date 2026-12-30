import assert from 'node:assert/strict';
import test from 'node:test';
import { installScrollRetention } from '../src/lib/scroll-retention.ts';

function surface() {
  const target = new EventTarget();
  target.scrollX = 0; target.scrollY = 0; target.innerHeight = 600;
  target.document = undefined;
  target.history = { state: { index: 0 }, replaceState(state) { this.state = state; }, pushState(state) { this.state = state; } };
  target.scrollTo = ({ left = 0, top = 0 }) => { target.scrollX = left; target.scrollY = top; };
  target.requestAnimationFrame = callback => setTimeout(() => callback(), 0);
  target.cancelAnimationFrame = id => clearTimeout(id);
  target.setTimeout = setTimeout; target.clearTimeout = clearTimeout;
  return target;
}

test('scroll retention saves each history entry and restores a back destination', async () => {
  const oldDocument = globalThis.document;
  globalThis.document = Object.assign(new EventTarget(), {
    documentElement: { scrollHeight: 1800 }, body: Object.assign(new EventTarget(), { style: { position: '', top: '' } }),
  });
  const target = surface();
  const retention = installScrollRetention(target);
  target.scrollY = 420; target.dispatchEvent(new Event('scrollend'));
  const first = target.history.state;
  target.history.state = { index: 1, __anyListScrollKey: 'next', __anyListScrollPoint: { x: 0, y: 0 } };
  target.scrollY = 0; target.dispatchEvent(new Event('popstate'));
  target.history.state = first; target.dispatchEvent(new Event('popstate'));
  // The destination entry is selected by popstate, then the controller waits
  // for the hydrated layout before applying the saved point.
  retention.restore({ x: 0, y: 420 });
  await new Promise(resolve => setTimeout(resolve, 10));
  assert.equal(target.scrollY, 420);
  retention.destroy(); globalThis.document = oldDocument;
});

test('user input cancels async restoration before layout is tall enough', async () => {
  const oldDocument = globalThis.document;
  globalThis.document = Object.assign(new EventTarget(), {
    documentElement: { scrollHeight: 200 }, body: Object.assign(new EventTarget(), { style: { position: '', top: '' } }),
  });
  const target = surface();
  target.history.state = { index: 2, __anyListScrollKey: 'entry', __anyListScrollPoint: { x: 0, y: 500 } };
  const retention = installScrollRetention(target);
  target.dispatchEvent(new Event('popstate'));
  target.dispatchEvent(new Event('wheel'));
  globalThis.document.documentElement.scrollHeight = 1200;
  await new Promise(resolve => setTimeout(resolve, 10));
  assert.equal(target.scrollY, 0);
  retention.destroy(); globalThis.document = oldDocument;
});

test('before-preparation saves the outgoing offset and respects a fixed modal body', () => {
  const oldDocument = globalThis.document;
  globalThis.document = Object.assign(new EventTarget(), {
    documentElement: { scrollHeight: 1800 }, body: Object.assign(new EventTarget(), { style: { position: 'fixed', top: '-735px' } }),
  });
  const target = surface();
  const retention = installScrollRetention(target);
  target.scrollY = 0;
  globalThis.document.dispatchEvent(Object.assign(new Event('astro:before-preparation'), { navigationType: 'push' }));
  assert.equal(target.history.state.__anyListScrollPoint.y, 735);
  retention.destroy(); globalThis.document = oldDocument;
});

