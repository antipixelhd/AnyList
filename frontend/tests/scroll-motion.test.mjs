import assert from "node:assert/strict";
import test from "node:test";
import { initializeScrollMotion } from "../src/lib/scroll-motion.ts";

function installDomEnv(t) {
  const listeners = new Map();
  const addListener = (map, type, fn) => {
    if (!map.has(type)) map.set(type, new Set());
    map.get(type).add(fn);
  };
  const removeListener = (map, type, fn) => map.get(type)?.delete(fn);
  class FakeObserver {
    observe() {}
    disconnect() {}
  }
  const globals = {
    innerHeight: 800,
    scrollY: 0,
    matchMedia: () => ({ matches: false, addEventListener() {} }),
    requestAnimationFrame: () => 1,
    cancelAnimationFrame() {},
    MutationObserver: FakeObserver,
    ResizeObserver: FakeObserver,
    window: {
      visualViewport: null,
      addEventListener: (type, fn) => addListener(listeners, type, fn),
      removeEventListener: (type, fn) => removeListener(listeners, type, fn),
    },
  };
  const saved = Object.fromEntries(
    Object.keys(globals).map((key) => [key, Object.getOwnPropertyDescriptor(globalThis, key)]),
  );
  Object.assign(globalThis, globals);
  t.after(() => {
    for (const [key, desc] of Object.entries(saved)) {
      if (desc) Object.defineProperty(globalThis, key, desc);
      else delete globalThis[key];
    }
  });
}

function makeCard({ top = 100, bottom = 300, visible = true } = {}) {
  const attrs = new Set();
  const classes = new Set();
  const animations = [];
  const card = {
    isConnected: true,
    parentElement: null,
    ownerDocument: { timeline: { currentTime: 100 } },
    classList: {
      add: (c) => classes.add(c),
      remove: (c) => classes.delete(c),
      contains: (c) => classes.has(c),
    },
    setAttribute: (name) => attrs.add(name),
    hasAttribute: (name) => attrs.has(name),
    getClientRects: () => (visible ? [{}] : []),
    getBoundingClientRect: () => ({ top, bottom, height: bottom - top }),
    matches: () => false,
    animate(frames, timing) {
      const anim = {
        frames,
        timing,
        startTime: null,
        cancelled: false,
        cancel() {
          this.cancelled = true;
        },
        addEventListener() {},
      };
      animations.push(anim);
      return anim;
    },
    _animations: animations,
    _attrs: attrs,
    _classes: classes,
    setVisible(next) {
      visible = next;
    },
  };
  return card;
}

test("replayVisible animates visible cards even when once:true removed them from scroll tracking", (t) => {
  installDomEnv(t);
  const visibleCard = makeCard({ top: 120, bottom: 360, visible: true });
  const offscreenCard = makeCard({ top: 1100, bottom: 1340, visible: true });
  const root = {
    querySelectorAll: () => [visibleCard, offscreenCard],
    addEventListener() {},
  };
  const controller = new AbortController();
  const motion = initializeScrollMotion(root, controller.signal, ".browse-card-body", "browse-scroll-reveal", {
    animateInitial: true,
    deferHidden: true,
    downwardOnly: true,
    scaleEntrance: true,
    once: true,
    appearedAttribute: "data-browse-appeared",
  });

  // Initial mount animated the visible card once and prepared the offscreen card.
  assert.equal(visibleCard._animations.length, 1);
  assert.equal(visibleCard._animations[0].timing.id, "browse-scale-entrance");
  assert.equal(offscreenCard._animations.length, 0);
  assert.equal(offscreenCard._classes.has("browse-scroll-reveal"), true);

  // Switching back to the tab calls replayVisible(): visible cards must zoom in again.
  motion.replayVisible();
  assert.equal(visibleCard._animations.length, 2);
  assert.equal(visibleCard._animations[0].cancelled, true);
  assert.equal(visibleCard._animations[1].frames[0].scale, "0.92");
  assert.equal(visibleCard._animations[1].timing.id, "browse-scale-entrance");
  assert.equal(offscreenCard._animations.length, 0);

  controller.abort();
});

test("replayVisible animates cards on a newly shown hidden tab (deferHidden:true)", (t) => {
  installDomEnv(t);
  const tabCard = makeCard({ top: 80, bottom: 320, visible: false });
  const root = {
    querySelectorAll: () => [tabCard],
    addEventListener() {},
  };
  const controller = new AbortController();
  const motion = initializeScrollMotion(root, controller.signal, ".browse-card-body", "browse-scroll-reveal", {
    animateInitial: false,
    deferHidden: true,
    downwardOnly: true,
    scaleEntrance: true,
    once: true,
    appearedAttribute: "data-browse-appeared",
  });

  assert.equal(tabCard._animations.length, 0);

  // Tab becomes visible and browse-shell invokes replayVisible().
  tabCard.setVisible(true);
  motion.replayVisible();
  assert.equal(tabCard._attrs.has("data-browse-appeared"), true);
  assert.equal(tabCard._animations.length, 1);
  assert.equal(tabCard._animations[0].frames[0].scale, "0.92");

  controller.abort();
});
