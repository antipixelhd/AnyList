import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import { runInNewContext } from 'node:vm';
import { transpile, ScriptTarget } from 'typescript';
import test from 'node:test';
import { dropdownTiming } from '../src/lib/dropdown-arrow-motion.ts';

function fixture(reduced = false) {
  const animations = [], rotations = [];
  const source = readFileSync(new URL('../src/lib/ui-motion.ts', import.meta.url), 'utf8')
    .replace(/^import .*;\r?\n/gm, '').replace(/\bexport /g, '');
  const context = {
    dropdownTiming,
    matchMedia: () => ({ matches: reduced }),
    createDropdownArrowMotion: () => ({ play: (...args) => rotations.push(args), cancel() {} }),
    animate: (element, values, timing) => {
      const control = { stop() {this.stopped=true;}, cancel() {this.cancelled=true;}, finished: new Promise(() => {}) };
      animations.push({ element, values, timing, control });
      return control;
    },
  };
  runInNewContext(transpile(source, { target: ScriptTarget.ES2022 }) + '\nthis.api = { showDialog, showMenu, hideMenu, reveal, cancelUiMotion, cancelUiMotionImmediately };', context);
  const properties = new Map();
  const panel = {
    hidden: true, inert: true,
    addEventListener() {},
    removeAttribute() {},
    showModal() { this.open = true; },
    getClientRects: () => [{}],
    hasAttribute: () => false,
    style: { removeProperty: name => properties.delete(name) },
  };
  return { ...context.api, animations, rotations, panel };
}

test('profile editor opens immediately with the longer entrance only when motion is enabled', () => {
  for (const reduced of [false, true]) {
    const f = fixture(reduced);
    f.panel.hasAttribute = name => name === 'data-profile-list-editor' || name === 'data-motion-fade';
    const entrance=f.showDialog(f.panel);
    assert.equal(f.panel.open, true);
    assert.equal(f.animations.length, reduced ? 0 : 1);
    if (reduced) {
      assert.equal(entrance,null);
      continue;
    }
    assert.equal(entrance,f.animations[0].control);
    assert.equal(f.animations[0].timing.duration, .25);
    assert.equal(f.animations[0].timing.ease, 'easeInOut');
    assert.equal(f.animations[0].values.transform[0], 'scale(.98)');
  }
});

test('initial menu visibility settles without scheduling an entrance animation', () => {
  const f = fixture();
  f.showMenu(f.panel, true);
  assert.equal(f.panel.hidden, false);
  assert.equal(f.panel.inert, false);
  assert.equal(f.animations.length, 0);
  assert.equal(f.rotations[0][2].duration, 0);
});

test('ordinary surfaces preserve their original stop behavior',()=>{
  const f=fixture();f.showMenu(f.panel);f.showMenu(f.panel);
  assert.equal(f.animations[0].control.stopped,true);
  assert.equal(f.animations[0].control.cancelled,undefined);
});

test('an anchored editor can cancel its own entrance without changing viewer cleanup',()=>{
  const f=fixture();f.showMenu(f.panel);
  f.cancelUiMotionImmediately({contains:element=>element===f.panel});
  assert.equal(f.animations[0].control.cancelled,true);
  assert.equal(f.animations[0].control.stopped,undefined);
});

test('user dropdown interactions share their slower duration with the arrow', () => {
  const f = fixture();
  f.showMenu(f.panel);
  assert.equal(f.animations[0].timing.duration, .26);
  assert.equal(f.rotations[0][2], f.animations[0].timing);
  void f.hideMenu(f.panel);
  assert.equal(f.animations[1].timing.duration, .18);
  assert.equal(f.rotations[1][2], f.animations[1].timing);
});

test('ordinary content reveals keep their timing and never rotate dropdown arrows', () => {
  const f = fixture();
  f.reveal(f.panel);
  assert.equal(f.rotations.length, 0);
  assert.equal(f.animations[0].timing.duration, .18);
});

test('native dropdown disclosures still synchronize their chevrons', () => {
  const f = fixture();
  f.panel.parentElement = { matches: () => true };
  f.reveal(f.panel);
  assert.equal(f.animations[0].timing.duration, .26);
  assert.equal(f.rotations[0][2], f.animations[0].timing);
});
