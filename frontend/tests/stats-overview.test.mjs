import assert from 'node:assert/strict';
import test from 'node:test';
import { barChartRows, headlineValues, distributionColor, distributionRows, knownRows, metricValue, watchYearRows } from '../src/lib/stats-overview-data.ts';
import { createOverviewLoader, overviewPollDelay } from '../src/lib/stats-overview-request.ts';

test('Games distributions keep the displayed category labels on first paint', () => {
  const data = { statuses: [{ key: 'completed', label: 'Finished playing', titles: 3 }] };
  assert.equal(distributionRows(data, 'statuses', true)[0].label, 'Finished playing');
  assert.equal(distributionRows(data, 'statuses')[0].label, 'Completed');
});

test('distribution legends and chart segments share category colors and the profile accent', () => {
  const accent = 'rgb(125, 64, 230)';
  for (const key of ['playing', 'watching', 'movie', 'US']) {
    assert.equal(distributionColor(key), 'var(--stats-cyan)');
    assert.equal(distributionColor(key, accent), accent);
  }
  for (const key of ['completed', 'played', 'paused', 'dropped', 'planning', 'custom-category']) {
    assert.match(distributionColor(key), /^#[0-9a-f]{6}$/);
    assert.equal(distributionColor(key, accent), distributionColor(key));
  }
});

test('upgrade and initial generation polling respect durable retry backoff', () => {
  const now = Date.parse('2026-10-23T12:00:00Z');
  const backedOff = {status:'ready', overview:{}, refreshing:true, next_update_at:'2026-10-23T13:00:00Z'};
  assert.equal(overviewPollDelay(backedOff, now), 3_600_000);
  assert.equal(overviewPollDelay({...backedOff, status:'error', overview:null}, now), 3_600_000);
  assert.equal(overviewPollDelay({...backedOff, next_update_at:'2026-10-23T11:59:00Z'}, now), 5_000);
  assert.equal(overviewPollDelay({...backedOff, status:'error', overview:null, next_update_at:'2026-10-23T11:59:00Z'}, now), 30_000);
  assert.equal(overviewPollDelay({...backedOff, refreshing:false}, now), null);
});

test('incomplete runtime is a lower bound and unavailable means remain absent', () => {
  const data = { media_type: 'all', totals: { listed_titles: 2, watched_titles: 2, episode_plays: 3, distinct_episodes: 1, watch_minutes: 1440, watch_days: 1, planned_minutes: 0, planned_days: 0, mean_score: null, standard_deviation: null, rated_titles: 0 }, coverage: { runtime_known_plays: 1, runtime_estimated_plays: 0, runtime_missing_plays: 2, planned_unknown_titles: 1 } };
  const values = headlineValues(data);
  assert.equal(values[2].value, '≥ 1.00');
  assert.equal(values[3].value, '—');
  assert.equal(values[4].value, '—');
  assert.equal(values[3].label, 'Days planned');
  data.totals.planned_minutes = 1440;
  data.totals.planned_days = 1;
  assert.equal(headlineValues(data)[3].value, '≥ 1.00');
  data.coverage.planned_unknown_titles = 0;
  assert.equal(headlineValues(data)[3].value, '1.00');
  assert.equal(metricValue({ minutes: 120, mean_score: null }, 'hours'), 2);
  assert.equal(metricValue({ mean_score: null }, 'mean_score'), null);
});

test('country percentages use fractional title shares while exposing overlapping counts', () => {
  const rows = distributionRows({ countries: [{ key: 'US', titles: 2, share: 1.5 }, { key: 'GB', titles: 1, share: .5 }] }, 'countries');
  assert.deepEqual(rows.map(row => [row.titles, row.percent]), [[2, 75], [1, 25]]);
});

test('visible breakdowns omit unknown metadata without changing stored rows or totals', () => {
  const countries = [{key:'US', titles:2, share:1.5}, {key:'GB', titles:1, share:.5}, {key:'Unknown', titles:3, share:3}];
  const rows = distributionRows({countries}, 'countries');
  assert.deepEqual(rows.map(row => [row.key, row.percent]), [['US',75],['GB',25]]);
  assert.equal(countries.length, 3);
  assert.deepEqual(knownRows([{key:'2020'}, {key:'Unknown'}]), [{key:'2020'}]);
  assert.deepEqual(distributionRows({countries:[{key:'Unknown',titles:1,share:1}]}, 'countries'), []);
});

test('watch years include all recorded years without calendar gaps or changing lifetime rows', () => {
  const rows = [2024, 2025, 2026].map(year => ({ key: String(year), titles: year === 2025 ? 0 : 1, mean_score: null }));
  assert.deepEqual(watchYearRows(rows).map(row=>row.key), ['2024','2026']);
  assert.equal(rows.length, 3);
});

test('bar charts omit empty buckets while preserving populated order and source data', () => {
  const rows = [{ key: '1', titles: 0 }, { key: '2', titles: 3, minutes: 0 }, { key: '3', titles: 0 }, { key: '4', titles: 1 }, { key: 'Unknown', titles: 2 }];
  assert.deepEqual(barChartRows(rows).map(row => row.key), ['2', '4']);
  assert.equal(rows.length, 5);
  assert.deepEqual(barChartRows([{ key: '1', titles: 0 }]), []);
});

test('latest media request wins, privacy denial clears data, and navigation cancels callbacks', async t => {
  const requests = [], rendered = [], errors = [];
  t.mock.method(globalThis, 'fetch', (url, options) => new Promise(resolve => requests.push({ url, options, resolve })));
  const loader = createOverviewLoader('viewer name', { render: value => rendered.push(value), onError: (...args) => errors.push(args), onBusy() {} });
  const first = loader.load('movie'), second = loader.load('series');
  assert.equal(requests[0].options.signal.aborted, true);
  assert.equal(requests[1].options.cache, 'no-store');
  assert.match(requests[1].url, /viewer%20name\/stats\/overview\?media_type=series$/);
  requests[1].resolve(Response.json({ generation: 2 })); await second;
  requests[0].resolve(Response.json({ generation: 1 })); await first;
  assert.deepEqual(rendered, [{ generation: 2 }]);
  const denied = loader.load('all'); requests[2].resolve(new Response(null, { status: 403 })); await denied;
  assert.deepEqual(errors, [['This profile is private.', true]]);
  const redirected = loader.load('all'); requests[3].resolve({ redirected: true }); await redirected;
  assert.deepEqual(errors[1], ['Sign in to view these statistics.', true]);
  const pending = loader.load('all'); loader.stop(); requests[4].resolve(Response.json({ generation: 3 })); await pending;
  assert.equal(rendered.length, 1);
});
