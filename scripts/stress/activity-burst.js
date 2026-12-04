// Simultaneous list edits through the same authenticated proxy used by editors.
import { sleep } from 'k6';
import { SharedArray } from 'k6/data';
import exec from 'k6/execution';
import http from 'k6/http';
import { Counter, Rate, Trend } from 'k6/metrics';

const origin = 'http://127.0.0.1:57641';
const fixture = new SharedArray('activity burst fixture', () => [JSON.parse(open(__ENV.STRESS_BURST_FIXTURE))])[0];
const edits = new Counter('activity_edits');
const failures = new Rate('activity_edit_failed');
const editTime = new Trend('activity_edit_ms', true);
const operationTime = Object.fromEntries([
  'movie_complete', 'movie_rate', 'movie_revert', 'second_movie_complete', 'movie_remove',
  'game_add', 'game_edit', 'game_revert',
].map(operation => [operation, new Trend('activity_' + operation + '_ms', true)]));
const homeTime = new Trend('activity_home_ms', true);
const homeFailures = new Rate('activity_home_failed');
const editDone = new Counter('activity_editors_finished');
const editorFinishedAt = new Trend('activity_editor_finished_at');

export const options = {
  scenarios: {
    editors: { executor: 'per-vu-iterations', exec: 'edit', vus: fixture.actors.length, iterations: 1,
      maxDuration: '60s', gracefulStop: '5s' },
    feed: { executor: 'constant-arrival-rate', exec: 'read', rate: 2, timeUnit: '1s',
      preAllocatedVUs: 2, maxVUs: 4, duration: '35s', gracefulStop: '5s' },
  },
  thresholds: { activity_edit_failed: ['rate<0.01'], activity_home_failed: ['rate<0.01'] },
  summaryTrendStats: ['count', 'med', 'p(95)', 'max'],
  systemTags: ['scenario', 'status', 'method', 'name'],
};

function request(actor, method, path, body, name) {
  const headers = { Cookie: 'token=' + actor.token, Origin: origin, Referer: origin + '/home' };
  if (body) headers['Content-Type'] = 'application/json';
  return http.request(method, origin + '/api/proxy/tracking/' + path, body ? JSON.stringify(body) : null,
    { headers, tags: { name }, timeout: '15s', redirects: 0 });
}

function save(actor, operation, path, body, validate, method = 'PATCH') {
  const response = request(actor, method, path, body, operation);
  let valid = false, payload;
  try { payload = response.json(); valid = response.status === 200 && validate(payload); } catch {}
  edits.add(1);
  failures.add(!valid);
  editTime.add(response.timings.duration);
  operationTime[operation].add(response.timings.duration);
  if (!valid) console.warn('Edit failed', method, response.status);
  return valid ? payload : null;
}

export function edit() {
  const actor = fixture.actors[exec.scenario.iterationInTest];
  const movie = 'entry/' + actor.movie;
  const removed = 'entry/' + actor.removed;
  const game = 'games/entries/' + actor.game;
  save(actor, 'movie_complete', movie, { status: 'completed', manual_score: 8 }, row => row.status === 'completed' && row.score === 8);
  save(actor, 'movie_rate', movie, { manual_score: 9 }, row => row.score === 9);
  save(actor, 'movie_revert', movie, { manual_score: 8 }, row => row.score === 8);
  save(actor, 'second_movie_complete', removed, { status: 'completed' }, row => row.status === 'completed');
  save(actor, 'movie_remove', removed + '?confirmed=true', null, row => row.deleted === true, 'DELETE');
  // A second wave arrives after quiet time. Undo playtime and score in the same window.
  sleep(5);
  let revision;
  for (const [operation, seconds, score] of [['game_add', 3600, 8], ['game_edit', 7200, 9], ['game_revert', 3600, 8]]) {
    const saved = save(actor, operation, game, { status: 'playing', total_seconds: seconds, score, revision },
      row => row.status === 'playing' && row.total_seconds === seconds && row.score === score);
    revision = saved?.revision;
  }
  editDone.add(1);
  editorFinishedAt.add(Date.now());
}

export function read() {
  const response = request(fixture.observer, 'GET', 'home/activity', null, 'home_activity');
  homeTime.add(response.timings.duration);
  let valid = false;
  try { valid = response.status === 200 && Array.isArray(response.json('results')); } catch {}
  homeFailures.add(!valid);
}

export function handleSummary(data) {
  return { [__ENV.STRESS_K6_SUMMARY]: JSON.stringify(data) };
}
