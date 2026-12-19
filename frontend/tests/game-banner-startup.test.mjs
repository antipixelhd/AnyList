import test from 'node:test';
import assert from 'node:assert/strict';
import {readFileSync} from 'node:fs';
import {runInNewContext} from 'node:vm';
import {gameBannerVisit,prepareGameBanner} from '../src/lib/game-banner-visit.js';

const component = readFileSync(new URL('../src/components/GameBannerStartup.astro', import.meta.url), 'utf8');
const script = component.match(/const startup = `([\s\S]*?)`;/)[1]
  .replace('${prepareGameBanner.toString()}', () => prepareGameBanner.toString())
  .replace('${gameBannerVisit.toString()}', () => gameBannerVisit.toString());
const key = 'game-banner:viewer:7';
const primary = 'https://cdn.example/primary';
const mobilePrimary = 'https://cdn.example/mobile';
const first = 'https://cdn.example/first';
const second = 'https://cdn.example/second';

function entry(bannerKey = key) {
  const image = {dataset: {desktop: primary, mobile: mobilePrimary}, hidden: true};
  const root = {dataset: {gameBannerKey: bannerKey}, querySelector: () => image};
  return {root, image};
}

function fixture(options = {}) {
  const {root, image} = entry();
  const stored = new Map(Object.entries(options.stored || {}));
  const localStorage = {getItem: name => stored.get(name), setItem: (name, value) => stored.set(name, value)};
  if (options.references) {
    gameBannerVisit(() => localStorage, key, false, false, '', undefined).remember(first, [first, second]);
  }
  if (options.scenes) root.dataset.gameBannerScenes = JSON.stringify(options.scenes);
  if (options.prepared) {
    root.dataset.gameBannerAnimation = options.prepared.animation ?? '';
    root.dataset.gameBannerUntil = String(options.prepared.until);
  }
  if (options.pinned) root.querySelector = () => null;
  const context = {localStorage, matchMedia: query => ({matches: query.includes('650') ? !!options.mobile : !!options.reduced}),
    document: {currentScript: {closest: () => root}}};
  runInNewContext(script, context);
  return {root, image, stored, context};
}

test('cold animation and cycle do not assign a provisional asset', () => {
  for (const settings of [{animated: true}, {cycle: true}]) {
    const {root, image} = fixture({stored: {[key]: JSON.stringify(settings)}});
    assert.equal(root.dataset.gameBannerPending, 'true');
    assert.equal(image.src, undefined);
  }
});

test('a warm cycle assigns the selected URL before mount without advancing it', () => {
  const {root, image, stored} = fixture({references: true, stored: {[key]: '{"cycle":true}', [`${key}:position:false`]: '1'}});
  assert.equal(image.src, second);
  assert.equal(root.dataset.gameBannerInitial, second);
  assert.equal(stored.get(`${key}:position:false`), '1');
});

test('mobile uses prepared scenes and reduced motion uses static artwork', () => {
  const mobile = fixture({mobile: true, scenes: [first, second], stored: {[key]: '{"cycle":true,"animated":true}'}});
  assert.equal(mobile.image.src, first);
  const reduced = fixture({reduced: true, stored: {[key]: '{"animated":true}'}});
  assert.equal(reduced.image.src, primary);
  assert.equal(reduced.stored.get(key), '{"animated":true}');
});

test('a shared fresh animation supplies the first image in a browser with no game references', () => {
  const until = Date.now()+60_000;
  const options = {stored: {'game-banner:viewer:defaults': '{"animated":true}'}, prepared: {animation: first, until}};
  assert.equal(fixture(options).image.src, first);
  assert.equal(fixture({...options, reduced:true}).image.src, primary);
  assert.equal(fixture({...options, mobile:true}).image.src, mobilePrimary);
  assert.equal(fixture({...options, prepared:{animation:null, until}}).image.src, primary);
  const expired=fixture({...options, prepared:{animation:first, until:Date.now()-1}});
  assert.equal(expired.image.src, undefined);
  assert.equal(expired.root.dataset.gameBannerPending, 'true');
  const override=fixture({...options, stored:{...options.stored,[key]:'{"animated":false}'}});
  assert.equal(override.image.src, primary);
});

test('an incoming account uses its own preferences and a prepared image is assigned once', () => {
  const {context} = fixture({stored: {'game-banner:viewer:defaults': '{"cycle":true}'}});
  const incoming = entry('game-banner:another:8');
  context.document.currentScript = {closest: () => incoming.root};
  runInNewContext(script, context);
  assert.equal(incoming.image.src, primary);
  incoming.image.src = second;
  runInNewContext(script, context);
  assert.equal(incoming.image.src, second);
});

test('pinned markup and unavailable storage keep a primary decoded by the browser', () => {
  const pinned = fixture({pinned: true, stored: {[key]: '{"cycle":true}'}});
  assert.equal(pinned.root.dataset.gameBannerPending, undefined);
  assert.equal(pinned.image.src, undefined, 'server-rendered pinned images bypass the selector');
  const {context} = fixture();
  const incoming = entry();
  context.localStorage.getItem = () => { throw Error('blocked'); };
  context.document.currentScript = {closest: () => incoming.root};
  runInNewContext(script, context);
  assert.equal(incoming.image.src, primary);
});
