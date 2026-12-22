import test from 'node:test';
import assert from 'node:assert/strict';
import {expandQuickSearchRegion, quickSearchPointInRegions} from '../src/lib/quick-search-layout.ts';

const card = (bottom, bottomBuffer = 0) => expandQuickSearchRegion(
  {left: 100, top: 200, right: 300, bottom}, 18, 12, bottomBuffer);

test('short cards get a forgiving bottom buffer while full cards end at the card edge', () => {
  const short = card(360, 18);
  const full = card(360);

  assert.equal(quickSearchPointInRegions({x: 200, y: 370}, [short]), true);
  assert.equal(quickSearchPointInRegions({x: 200, y: 379}, [short]), false);
  assert.equal(quickSearchPointInRegions({x: 200, y: 370}, [full]), false);
});

test('expanded card regions preserve horizontal and inter-card gutters', () => {
  const left = expandQuickSearchRegion({left: 100, top: 200, right: 240, bottom: 320});
  const right = expandQuickSearchRegion({left: 260, top: 200, right: 400, bottom: 320});

  assert.equal(quickSearchPointInRegions({x: 250, y: 250}, [left, right]), true);
  assert.equal(quickSearchPointInRegions({x: 80, y: 250}, [left, right]), false);
});

test('header region keeps the search bar and nearby hint area open', () => {
  const header = expandQuickSearchRegion({left: 100, top: 40, right: 400, bottom: 120}, 18, 14, 12);

  assert.equal(quickSearchPointInRegions({x: 90, y: 35}, [header]), true);
  assert.equal(quickSearchPointInRegions({x: 250, y: 128}, [header]), true);
  assert.equal(quickSearchPointInRegions({x: 250, y: 140}, [header]), false);
});

test('empty backdrop outside all regions dismisses', () => {
  const regions = [
    expandQuickSearchRegion({left: 100, top: 40, right: 400, bottom: 120}, 18, 14, 12),
    card(360, 18),
  ];

  assert.equal(quickSearchPointInRegions({x: 50, y: 500}, regions), false);
  assert.equal(quickSearchPointInRegions({x: 200, y: 400}, regions), false);
});
