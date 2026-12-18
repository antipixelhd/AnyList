import assert from 'node:assert/strict';
import test from 'node:test';
import { createLoadingReveal, cancelLoadingReveals, revealImageWhenReady, scheduleArtworkPulse, settleProfileTab, settleNavigationContent } from '../src/lib/loading-reveal.ts';

function fixture({ reduced = false, top = 20 } = {}) {
  const calls = [];
  const element = {
    isConnected: true,
    ownerDocument: { defaultView: { innerHeight: 800, matchMedia: () => ({ matches: reduced }) } },
    closest: () => null,
    getBoundingClientRect: () => ({ width: 40, height: 40, top, bottom: top + 40 }),
    animate(frames, timing) {
      let resolve;
      const call = { frames, timing, cancelled: false, finished: new Promise(done => { resolve = done; }),
        finish() { resolve(); }, cancel() { this.cancelled = true; resolve(); } };
      calls.push(call);
      return call;
    },
  };
  return { element, calls };
}

test('navigation settles ready content from partial opacity and replaces an interrupted entrance', () => {
  const { element, calls } = fixture();
  const controller = new AbortController();
  settleNavigationContent(element, 'page', controller.signal);
  settleNavigationContent(element, 'tab', controller.signal);
  settleNavigationContent(element, 'tab', controller.signal, 4);
  assert.deepEqual(calls.map(call => [call.frames, call.timing.duration, call.cancelled]), [
    [{ opacity: [.78, 1], translate: ['0 6px', '0 0'] }, 285, true],
    [{ opacity: [.78, 1] }, 220, true],
    [{ opacity: [.78, 1], translate: ['0 4px', '0 0'] }, 220, false],
  ]);
  controller.abort();
  assert.equal(calls[2].cancelled, true);
  settleNavigationContent(element, 'page', controller.signal);
  const reduced = fixture({ reduced: true });
  settleNavigationContent(reduced.element, 'tab');
  assert.equal(calls.length, 3);
  assert.equal(reduced.calls.length, 0);
});

for (const end of ['finish','interrupt','abort','reduce','disabled']) test(`profile crossfade cleans up both panels on ${end}`, async () => {
  const {element, calls} = fixture();
  const controller = new AbortController();
  const reduced = Object.assign(new EventTarget(), {matches:end==='disabled'});
  const view = {innerHeight:800, scrollY:0, matchMedia:()=>reduced};
  const layer = {style:{},animate:element.animate,append(node){node.parentElement=this;},remove(){this.removed=true;}};
  const doc = Object.assign(new EventTarget(), {defaultView:view, createElement:()=>layer,body:{append(){}}});
  element.ownerDocument = doc;
  const previous = {contains:()=>false,remove(){this.parentElement=null;}};
  settleProfileTab(element,previous,element,controller.signal);
  if (end==='disabled') {
    assert.equal(calls.length,0);
    assert.equal(previous.parentElement,undefined);
    return;
  }
  assert.equal(layer.inert,true);
  assert.deepEqual(calls.map(c=>c.frames),[{opacity:[1,0]},{opacity:[0,1]}]);
  for (const call of calls) assert.deepEqual(call.timing,{duration:220,easing:'cubic-bezier(0,0,.2,1)'});
  if (end==='interrupt') doc.dispatchEvent(new Event('anylist:profile-tab-changed'));
  if (end==='abort') controller.abort();
  if (end==='reduce') reduced.dispatchEvent(new Event('change'));
  if (end==='finish') calls.forEach(call=>call.finish());
  await new Promise(setImmediate);
  assert.equal(layer.removed,true);
  assert.equal(previous.parentElement,null);
  assert.ok(calls.every(call=>call.cancelled));
});

test('a whole card can enter with movement and constant artwork opacity', () => {
  const { element, calls } = fixture();
  const controller = new AbortController();
  settleNavigationContent(element, 'tab', controller.signal, 4, false);
  assert.deepEqual(calls[0].frames, { translate: ['0 4px', '0 0'] });
  controller.abort();
});

function hero(options = {}) {
  const {element,calls}=fixture(options);
  const image=Object.assign(new EventTarget(),element,{complete:false,naturalWidth:1280});
  const motion=Object.assign(new EventTarget(),{matches:!!options.reduced});
  image.ownerDocument.defaultView.matchMedia=()=>motion;
  const actions=[];
  image.animate=(frames,timing)=>Object.assign(element.animate(frames,timing),{
    pause:()=>actions.push('pause'),play:()=>actions.push('play'),
  });
  const controller=new AbortController();
  return {image,motion,actions,calls,controller,start:()=>revealImageWhenReady(image,controller.signal)};
}

test('only pending hero artwork fades once, in place, to the CSS opacity',()=>{
  const f=hero();
  f.start();
  assert.deepEqual(f.actions,['pause']);
  f.image.dispatchEvent(new Event('load'));
  f.image.dispatchEvent(new Event('load'));
  assert.deepEqual(f.actions,['pause','play']);
  assert.deepEqual(f.calls[0].frames,[{opacity:0},{}]);
  assert.equal(f.calls[0].timing.duration,180);
  f.controller.abort();
  assert.equal(f.calls[0].cancelled,true);
  for(const field of ['complete','hidden']){
    const ready=hero();ready.image[field]=true;ready.start();
    assert.equal(ready.calls.length,0);
  }
  const reduced=hero({reduced:true});reduced.start();
  assert.equal(reduced.calls.length,0);
});

test('failed, superseded, offscreen and interrupted heroes never start a late fade',()=>{
  for(const reason of ['error','swap','offscreen','navigation','motion']){
    const f=hero({top:reason==='offscreen'?900:10});
    const cancel=f.start();
    if(reason==='error')f.image.dispatchEvent(new Event('error'));
    if(reason==='swap')cancel();
    if(reason==='navigation')f.controller.abort();
    if(reason==='motion')f.motion.dispatchEvent(new Event('change'));
    f.image.dispatchEvent(new Event('load'));
    assert.deepEqual(f.actions,['pause'],reason);
    assert.equal(f.calls[0].cancelled,true,reason);
  }
});

test('only a visible skeleton wait reveals ready content, once and without an exit delay', () => {
  let now = 0;
  const transition = createLoadingReveal(() => now);
  const { element, calls } = fixture();
  transition.finish(element);
  transition.begin();
  now = 99;
  transition.finish(element);
  assert.equal(calls.length, 0);
  transition.begin();
  now = 199;
  transition.begin(); // Repeated pending updates do not restart the clock.
  transition.finish(element);
  transition.finish(element);
  assert.equal(calls.length, 1);
  assert.deepEqual(calls[0].frames, { opacity: [0, 1], translate: ['0 6px', '0 0'] });
  assert.equal(calls[0].timing.duration, 225);
  cancelLoadingReveals(element);
  assert.equal(calls[0].cancelled, true);
});

test('fast artwork skips the pulse and a started pulse can finish over ready artwork', async t => {
  t.mock.timers.enable({ apis: ['setTimeout'] });
  const motion = Object.assign(new EventTarget(), { matches: false });
  const calls = [];
  let attached = 0, finish, enter, top = 20;
  const holder = {
    isConnected: true,
    ownerDocument: {
      defaultView: {
        innerHeight: 800, innerWidth: 500, matchMedia: () => motion,
        IntersectionObserver: class {
          constructor(callback) { enter = () => callback([{ isIntersecting: true }]); }
          observe() {}
          disconnect() {}
        },
      },
      createElement: () => ({
        setAttribute() {},
        remove() { attached--; },
        animate(_frames, timing) {
          calls.push(timing.duration);
          return { finished: new Promise(resolve => { finish = resolve; }), cancel() {} };
        },
      }),
    },
    getBoundingClientRect: () => ({ width: 50, height: 60, top, bottom: top + 60, left: 20, right: 70 }),
    append() { attached++; },
  };
  const controller = new AbortController();
  scheduleArtworkPulse(holder, controller.signal)(true);
  t.mock.timers.tick(120);
  assert.equal(attached, 0);
  const ready = scheduleArtworkPulse(holder, controller.signal);
  t.mock.timers.tick(120);
  ready(true);
  assert.equal(attached, 1);
  assert.deepEqual(calls, [180]);
  finish();
  await Promise.resolve();
  assert.equal(attached, 0);
  top = 900;
  scheduleArtworkPulse(holder, controller.signal);
  t.mock.timers.tick(120);
  assert.equal(attached, 0);
  top = 50;
  enter();
  t.mock.timers.tick(119);
  assert.equal(attached, 0);
  t.mock.timers.tick(1);
  assert.equal(attached, 1);
  controller.abort();
  assert.equal(attached, 0);
});

test('reduced motion, offscreen content and cancelled lifetimes do not animate', () => {
  let now = 0;
  const transition = createLoadingReveal(() => now);
  const offscreen = fixture({ top: 900 }), reduced = fixture({ reduced: true }), shown = fixture();
  const controller = new AbortController();
  transition.begin();
  now = 200;
  transition.finish([offscreen.element, reduced.element, shown.element], controller.signal);
  assert.equal(offscreen.calls.length + reduced.calls.length, 0);
  assert.equal(shown.calls.length, 1);
  controller.abort();
  assert.equal(shown.calls[0].cancelled, true);
  transition.begin();
  now = 400;
  transition.finish(shown.element, controller.signal);
  assert.equal(shown.calls.length, 1);
});

test('a newly known header settles the ready layout from the visible placeholder position', () => {
  let now = 0;
  const transition = createLoadingReveal(() => now);
  const { element, calls } = fixture();
  transition.begin();
  now = 200;
  transition.finish(element, undefined, -25);
  assert.deepEqual(calls[0].frames, { opacity: [0, 1], translate: ['0 -25px', '0 0'] });
  assert.equal(calls[0].timing.duration, 225);
  cancelLoadingReveals(element);
});
