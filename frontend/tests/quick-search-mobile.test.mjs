import test from 'node:test';
import assert from 'node:assert/strict';
import {readFileSync} from 'node:fs';
import {bindSearchSwipe, createMobileSearchTabs} from '../src/lib/quick-search-mobile.ts';
import {availableQuickSearchTabs} from '../src/lib/quick-search-data.ts';

test('Quick Search has no Show all control or toggle', () => {
  for (const file of ['components/QuickSearch.astro', 'lib/quick-search.ts', 'styles/tracker-activity-search.css']) {
    assert.doesNotMatch(readFileSync(new URL('../src/' + file, import.meta.url), 'utf8'),
      /show all|showAll|search-show-all/i);
  }
});

test('top matches favor normalized exact, then word prefixes, then partial matches in panel order', () => {
  const tabs = createMobileSearchTabs();
  const best = labels => tabs.best(['movie', 'series', 'game', 'people', 'studio'], tab => labels[tab]);
  tabs.reset('ELDEN-ring');
  assert.equal(best({movie:'The Elden Ring Story', game:'Elden Ring'}), 'game');
  tabs.reset('jose');
  assert.equal(best({movie:'San Jose Story', people:'Jos\u00e9'}), 'people');
  tabs.reset('pix');
  assert.equal(best({movie:'Epicpix', studio:'Pixar'}), 'studio');
  assert.equal(best({movie:'Other', series:'Epicpix'}), 'series');
  assert.equal(best({series:'Pix', game:'Pix'}), 'series');
  assert.equal(best({}), undefined);
});

test('manual selection survives late matches and an empty response until query reset or reopen', () => {
  const tabs = createMobileSearchTabs();
  const order = ['all', 'game', 'people'];
  const best = () => tabs.best(availableQuickSearchTabs(order, {all:1,game:1}, new Set(), tabs.selected),
    tab => ({all:'The Doom Story', game:'Doom'})[tab]);
  tabs.reset('Doom');
  tabs.select('all');
  assert.equal(best(), 'all');
  tabs.select('people');
  tabs.reset('Doom');
  assert.equal(best(), 'people');
  tabs.reset('Doo');
  assert.equal(best(), 'game');
  tabs.select('all');
  tabs.reset('');
  assert.equal(tabs.selected, undefined);
});

test('dialog and backdrop swipes work without intercepting input, vertical scroll, taps or multitouch', () => {
  const dialog = new EventTarget();
  const input = {};
  const actions = [];
  const controller = new AbortController();
  let enabled = true;
  bindSearchSwipe(dialog, input, () => enabled, direction => actions.push(direction), controller.signal);
  function gesture(target, dx, dy, fingers = 1) {
    const start = new Event('touchstart', {cancelable:true});
    Object.defineProperty(start, 'target', {value:target});
    start.touches = Array(fingers).fill({identifier:1,clientX:240,clientY:700});
    assert.ok(dialog.dispatchEvent(start));
    const end = new Event('touchend', {cancelable:true});
    end.changedTouches = [{identifier:1,clientX:240+dx,clientY:700+dy}];
    return dialog.dispatchEvent(end);
  }
  assert.equal(gesture(dialog,-150,8), false);
  assert.equal(gesture({},100,10), false);
  assert.ok(gesture(input,120,0));
  assert.ok(gesture({},65,160));
  assert.ok(gesture(dialog,2,1));
  assert.ok(gesture(dialog,150,0,2));
  enabled = false;
  assert.ok(gesture(dialog,150,0));
  enabled = true;
  controller.abort();
  assert.ok(gesture(dialog,150,0));
  assert.deepEqual(actions, [1,-1]);
});
