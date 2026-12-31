import assert from 'node:assert/strict';
import test from 'node:test';
import {
  clearViewerCompareCache,
  extractViewerCompareData,
  extractViewerScores,
  publishViewerCompareIndex,
  readViewerCompareData,
  readViewerCompareScores,
  selectCompareGroups,
  shouldScrollToListTop,
  updateViewerCompareScore,
} from '../src/lib/profile-compare-data.ts';

const statuses = [
  ['watching', 'Watching'],
  ['completed', 'Completed'],
  ['planning', 'Planning'],
];

// [id, title, status, score, progress, updated, year, genres, favorite, base, rank]
const targetRows = [
  [1, 'breaking bad', 'completed', 10, 62, '2026-01-01', '2008', ['Drama'], true, null, 1],
  [2, 'better call saul', 'watching', 9, 40, '2026-01-02', '2015', ['Drama'], false, null, 2],
  [3, 'severance', 'watching', 8, 10, '2026-01-03', '2022', ['Sci-Fi'], false, null, 3],
  [4, 'unrated movie', 'planning', null, 0, '2026-01-04', '2024', ['Action'], false, null, 4],
  [5, 'target only scored', 'completed', 7, 1, '2026-01-05', '2020', ['Comedy'], false, null, 5],
];

// Note: Viewer has Breaking Bad in 'watching' (different from target's 'completed')
// and Severance in 'completed' (different from target's 'watching').
const viewerRows = [
  [1, 'breaking bad', 'watching', 8, 20, '2026-01-01', '2008', ['Drama'], false, null, 1],
  [2, 'better call saul', 'completed', 10, 63, '2026-01-02', '2015', ['Drama'], true, null, 2],
  [3, 'severance', 'completed', 9.5, 19, '2026-01-03', '2022', ['Sci-Fi'], false, null, 3],
  [4, 'unrated movie', 'completed', 7, 1, '2026-01-04', '2024', ['Action'], false, null, 4],
  [99, 'viewer only title', 'completed', 9, 1, '2026-01-06', '2023', ['Drama'], false, null, 5],
];

test('shared mode mirrors watched user statuses even when viewer status differs', () => {
  const viewerScores = extractViewerScores(viewerRows);
  const result = selectCompareGroups(targetRows, statuses, viewerScores, {
    showAll: false,
    sort: 'target',
  });

  // Only entries where BOTH users have a non-null score (ids 1, 2, 3); viewer-only id 99 is excluded.
  assert.equal(result.total, 3);
  assert.deepEqual(result.statusCounts, { completed: 1, watching: 2 });
  assert.deepEqual(result.groupCounts, { completed: 1, watching: 2 });

  // Target has id 1 in completed (even though viewer has it in watching)
  assert.deepEqual(result.groups.get('completed').map(e => [e.id, e.score, e.compareScore]), [
    [1, 10, 8],
  ]);
  // Target has ids 2 and 3 in watching, sorted by target score desc (9 before 8)
  assert.deepEqual(result.groups.get('watching').map(e => [e.id, e.score, e.compareScore]), [
    [2, 9, 10],
    [3, 8, 9.5],
  ]);
  assert.deepEqual(result.groups.get('planning'), []);
});

test('sorting by viewer reorders within each mirrored status section with nulls last', () => {
  const viewer = extractViewerCompareData(viewerRows);
  const result = selectCompareGroups(targetRows, statuses, viewer.scores, {
    showAll: true,
    sort: 'viewer',
  }, undefined, viewer.favorites, viewer.rows);

  assert.equal(result.total, 6);
  assert.deepEqual(result.statusCounts, { completed: 3, watching: 2, planning: 1 });
  assert.deepEqual(result.groups.get('completed').map(e => [e.id, e.score, e.compareScore]), [
    [99, null, 9],
    [1, 10, 8],
    [5, 7, null],
  ]);
  // In watching: id 2 (viewer 10) before id 3 (viewer 9.5)
  assert.deepEqual(result.groups.get('watching').map(e => [e.id, e.compareScore]), [
    [2, 10],
    [3, 9.5],
  ]);
  // In planning: id 4 (target null, viewer 7)
  assert.deepEqual(result.groups.get('planning').map(e => [e.id, e.score, e.compareScore]), [
    [4, null, 7],
  ]);
});

test('status and text filters preserve sidebar status counts across all matching statuses', () => {
  const viewerScores = extractViewerScores(viewerRows);
  const filtered = selectCompareGroups(targetRows, statuses, viewerScores, {
    showAll: false,
    sort: 'target',
    status: 'watching',
    genre: 'Drama',
  });

  // Drama shared entries: id 1 (completed) + id 2 (watching)
  assert.deepEqual(filtered.statusCounts, { completed: 1, watching: 1 });
  // Filtered to watching only: id 2
  assert.deepEqual(filtered.groupCounts, { watching: 1 });
  assert.deepEqual(filtered.orderedIds, [2]);
});

test('scoreFallback supports title_filters_only resident indexes without refetching', () => {
  const residentTarget = targetRows.map(row => [...row.slice(0, 3), null, ...row.slice(4)]);
  const fallbackScores = new Map([[1, 10], [2, 9]]);
  const viewerScores = extractViewerScores(viewerRows);

  const result = selectCompareGroups(
    residentTarget,
    statuses,
    viewerScores,
    { showAll: false, sort: 'target' },
    id => fallbackScores.get(id) ?? null,
  );
  assert.deepEqual(result.orderedIds, [2, 1]);
});

test('viewer compare cache reuses combined screen index for movie/series and isolates users', () => {
  clearViewerCompareCache();
  publishViewerCompareIndex('user-1', 'screen', 'all', { complete: true, results: viewerRows }, 1000);

  const movieScores = readViewerCompareScores('user-1', 'screen', 'movie', 60_000, 2000);
  assert.equal(movieScores?.get(1), 8);
  assert.equal(movieScores?.get(99), 9);

  // Live edit updates cached viewer score immediately
  updateViewerCompareScore('user-1', 'screen', 1, 9.5, true);
  assert.equal(readViewerCompareScores('user-1', 'screen', 'series', 60_000, 2500)?.get(1), 9.5);

  // Removing entry deletes its cached score
  updateViewerCompareScore('user-1', 'screen', 1, null, false);
  assert.equal(readViewerCompareScores('user-1', 'screen', 'all', 60_000, 2600)?.has(1), false);

  // Switching account isolates private viewer state
  assert.equal(readViewerCompareScores('user-2', 'screen', 'all', 60_000, 2700), undefined);
  clearViewerCompareCache();
});

test('mid-list scroll helper keeps near-top scroll and scrolls back to list top when scrolled deep', () => {
  assert.equal(shouldScrollToListTop(200, 220, 1200, 800), false);
  assert.equal(shouldScrollToListTop(340, 220, 1200, 800), false);
  assert.equal(shouldScrollToListTop(600, 220, 1200, 800), true);
  assert.equal(shouldScrollToListTop(400, 220, 150, 800), true);
});

test('compare data extracts and updates viewer favorites alongside scores', () => {
  const viewerData = extractViewerCompareData(viewerRows);
  assert.equal(viewerData.favorites.has(2), true);
  assert.equal(viewerData.favorites.has(1), false);

  const result = selectCompareGroups(
    targetRows,
    statuses,
    viewerData.scores,
    { showAll: false, sort: 'target' },
    undefined,
    viewerData.favorites,
  );
  // id 1 is target favorite only; id 2 is viewer favorite only; id 3 is neither
  assert.deepEqual(
    result.groups.get('completed').map(e => [e.id, e.favorite, e.compareFavorite]),
    [[1, true, false]],
  );
  assert.deepEqual(
    result.groups.get('watching').map(e => [e.id, e.favorite, e.compareFavorite]),
    [[2, false, true], [3, false, false]],
  );

  clearViewerCompareCache();
  publishViewerCompareIndex('user-1', 'screen', 'all', { complete: true, results: viewerRows }, 1000);
  assert.equal(readViewerCompareData('user-1', 'screen', 'movie', 60_000, 2000)?.favorites.has(2), true);
  updateViewerCompareScore('user-1', 'screen', 1, 9, true, true);
  assert.equal(readViewerCompareData('user-1', 'screen', 'all', 60_000, 2500)?.favorites.has(1), true);
  updateViewerCompareScore('user-1', 'screen', 2, 10, true, false);
  assert.equal(readViewerCompareData('user-1', 'screen', 'all', 60_000, 2600)?.favorites.has(2), false);
  clearViewerCompareCache();
});

test('All includes unrated viewer-only favorites once and respects scope and filters', () => {
  const rows = [...viewerRows, [100, 'new title', 'planning', null, 0, null, '2025', ['Drama'], true, null, 6]];
  const viewer = extractViewerCompareData(rows);
  const result = selectCompareGroups(targetRows, statuses, viewer.scores, {
    showAll: true, sort: 'target', favorites: true, genre: 'Drama', year: '2025',
  }, undefined, viewer.favorites, viewer.rows);
  assert.deepEqual(result.orderedIds, [100]);
  const [only] = result.groups.get('planning');
  assert.deepEqual([only.score, only.compareScore, only.favorite, only.compareFavorite], [null, null, false, true]);
  clearViewerCompareCache();
  publishViewerCompareIndex('me', 'screen', 'all', {complete: true, results: rows}, 1000);
  assert.equal(readViewerCompareData('me', 'screen', 'movie', 60000, 2000, true), undefined);
  updateViewerCompareScore('me', 'screen', 100, null, false);
  assert.equal(readViewerCompareData('me', 'screen', 'all', 60000, 2000).rows.has(100), false);
  clearViewerCompareCache();
});
