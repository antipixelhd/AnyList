import test from 'node:test';
import assert from 'node:assert/strict';
import {
  expandQuickSearchRegion,
  isQuickSearchBackdropTarget,
  quickSearchPointInRegions,
} from '../src/lib/quick-search-layout.ts';

const card = (bottom, bottomBuffer = 0) => expandQuickSearchRegion(
  {left: 100, top: 200, right: 300, bottom}, 18, 12, bottomBuffer);

test('backdrop target check allows dialog and empty results grid space, but rejects card children', () => {
  const dialog = {};
  const resultShell = {};
  const cardChild = {};

  assert.equal(isQuickSearchBackdropTarget(dialog, dialog, resultShell), true);
  assert.equal(isQuickSearchBackdropTarget(resultShell, dialog, resultShell), true);
  assert.equal(isQuickSearchBackdropTarget(cardChild, dialog, resultShell), false);
  assert.equal(isQuickSearchBackdropTarget(null, dialog, resultShell), false);
});

test('wide desktop 48px inter-card gutters stay keep-open while space below shorter cards dismisses', () => {
  const games = expandQuickSearchRegion({left: 100, top: 200, right: 400, bottom: 720}, 24, 16, 0);
  const people = expandQuickSearchRegion({left: 448, top: 200, right: 748, bottom: 360}, 24, 16, 18);

  // Midpoint of 48px gap between Games and People stays open
  assert.equal(quickSearchPointInRegions({x: 424, y: 280}, [games, people]), true);
  // Empty space far below People (level with lower Games rows) dismisses
  assert.equal(quickSearchPointInRegions({x: 600, y: 550}, [games, people]), false);
});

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
