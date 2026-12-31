import assert from 'node:assert/strict';
import test from 'node:test';
import {createMobileSearchTabs} from '../src/lib/quick-search-mobile.ts';

test('backend intent_score picks Games for elden ring and partial elden ri over movie ties', () => {
  const tabs = createMobileSearchTabs();
  tabs.reset('elden ring');
  const pick = tabs.best(['all', 'game', 'people', 'studio'], kind => ({
    all: {label: 'Elden Ring', intentScore: 79.0, hasResults: true, pending: false},
    game: {label: 'Elden Ring', intentScore: 98.9, hasResults: true, pending: false},
    people: {hasResults: false, pending: false},
    studio: {hasResults: false, pending: false},
  }[kind]), true);
  assert.equal(pick, 'game');

  tabs.reset('elden ri');
  const partialPick = tabs.best(['all', 'game', 'people', 'studio'], kind => ({
    all: {label: 'Elden Ri', intentScore: 74.8, hasResults: true, pending: false},
    game: {label: 'Elden Ring', intentScore: 88.5, hasResults: true, pending: false},
    people: {hasResults: false, pending: false},
    studio: {hasResults: false, pending: false},
  }[kind]), true);
  assert.equal(partialPick, 'game');
});

test('picks people and studios over documentary/prefix clashes using intent_score', () => {
  const tabs = createMobileSearchTabs();
  tabs.reset('tom cru');
  assert.equal(tabs.best(['all', 'game', 'people', 'studio'], kind => ({
    all: {label: 'Tom Cruise: An Unauthorized Biography', intentScore: 59.2, hasResults: true, pending: false},
    game: {hasResults: false, pending: false},
    people: {label: 'Tom Cruise', intentScore: 88.2, hasResults: true, pending: false},
    studio: {hasResults: false, pending: false},
  }[kind]), true), 'people');

  tabs.reset('fromsoft');
  assert.equal(tabs.best(['all', 'game', 'people', 'studio'], kind => ({
    all: {hasResults: false, pending: false},
    game: {label: 'FromSoft Collection', intentScore: 68.0, hasResults: true, pending: false},
    people: {hasResults: false, pending: false},
    studio: {label: 'FromSoftware', intentScore: 92.4, hasResults: true, pending: false},
  }[kind]), true), 'studio');
});

test('fallback lexical scoring strips leading articles when intent_score is absent', () => {
  const tabs = createMobileSearchTabs();
  tabs.reset('matrix');
  assert.equal(tabs.best(['all', 'game', 'people', 'studio'], kind => ({
    all: {label: 'The Matrix', hasResults: true, pending: false},
    game: {hasResults: false, pending: false},
    people: {hasResults: false, pending: false},
    studio: {label: 'Matrix Pictures', hasResults: true, pending: false},
  }[kind]), true), 'all');
});

test('hysteresis prevents tab flicker on close ties while still switching on decisive upgrades', () => {
  const tabs = createMobileSearchTabs();
  tabs.reset('the last of us');

  // Stage 1 preview: Series (all) and Game are within 2pt tie band -> preserves panelOrder ('all').
  const stage1 = tabs.best(['all', 'game', 'people', 'studio'], kind => ({
    all: {label: 'The Last of Us', intentScore: 95.8, hasResults: true, pending: true},
    game: {label: 'The Last of Us', intentScore: 97.4, hasResults: true, pending: true},
    people: {hasResults: false, pending: true},
    studio: {hasResults: false, pending: true},
  }[kind]), false);
  assert.equal(stage1, 'all');

  // Stage 2: Game edges ahead by 3.5 pts (< 6pt hysteresis) -> stays on 'all' to avoid flicker.
  const stage2Close = tabs.best(['all', 'game', 'people', 'studio'], kind => ({
    all: {label: 'The Last of Us', intentScore: 94.0, hasResults: true, pending: false},
    game: {label: 'The Last of Us', intentScore: 97.5, hasResults: true, pending: false},
    people: {hasResults: false, pending: false},
    studio: {hasResults: false, pending: false},
  }[kind]), true);
  assert.equal(stage2Close, 'all');

  // New query: Stage 1 shows weak movie hit (62), Stage 2 returns blockbuster game (96) -> decisive switch.
  tabs.reset('elden rign');
  const first = tabs.best(['all', 'game'], kind => ({
    all: {label: 'Elden Road', intentScore: 62.0, hasResults: true, pending: true},
    game: {hasResults: false, pending: true},
  }[kind]), false);
  assert.equal(first, 'all');

  const upgrade = tabs.best(['all', 'game'], kind => ({
    all: {label: 'Elden Road', intentScore: 62.0, hasResults: true, pending: false},
    game: {label: 'Elden Ring', intentScore: 86.4, hasResults: true, pending: false},
  }[kind]), true);
  assert.equal(upgrade, 'game');
});

test('manual tab selection always locks until query changes, and empty settled tab switches immediately', () => {
  const tabs = createMobileSearchTabs();
  tabs.reset('elden ring');
  tabs.select('studio');
  assert.equal(tabs.best(['all', 'game', 'studio'], kind => ({
    all: {label: 'Elden Ring', intentScore: 79.0, hasResults: true, pending: false},
    game: {label: 'Elden Ring', intentScore: 98.9, hasResults: true, pending: false},
    studio: {label: 'Elden Studio', intentScore: 60.0, hasResults: true, pending: false},
  }[kind]), true), 'studio');

  // Query change resets manual lock.
  tabs.reset('elden ring 2');
  assert.equal(tabs.selected, undefined);

  // If currently locked auto tab settles empty, switch immediately to best non-empty tab.
  tabs.reset('fromsoftware');
  assert.equal(tabs.best(['all', 'studio'], kind => ({
    all: {label: 'From', intentScore: 58.0, hasResults: true, pending: true},
    studio: {hasResults: false, pending: true},
  }[kind]), false), 'all');
  assert.equal(tabs.best(['studio'], kind => ({
    studio: {label: 'FromSoftware', intentScore: 92.0, hasResults: true, pending: false},
  }[kind]), true), 'studio');
});
