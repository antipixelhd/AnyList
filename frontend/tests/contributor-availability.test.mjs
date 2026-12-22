import test from 'node:test';
import {requestContributorPanel} from '../src/lib/contributor-panel.ts';
import assert from 'node:assert/strict';
import {
  contributorAvailability, defaultContributorGameRole, mergePersonTabRoles, personSwitchVisibility,
} from '../src/lib/contributor-availability.ts';

const empty = {movie:'empty',series:'empty',game:'available'};

test('a pending Screen domain keeps the actor choice open even with known Games', () => {
  for (const domain of ['movie','series']) {
    const roles = {actor:{...empty,[domain]:'unknown'},staff:empty};
    assert.equal(defaultContributorGameRole(roles,'actor',true),undefined);
    assert.equal(defaultContributorGameRole(roles,'actor',false),undefined);
    assert.equal(personSwitchVisibility(roles,'actor','game',true).domain,true);
  }
  assert.equal(defaultContributorGameRole({actor:empty,staff:empty},'actor',true),'actor');
  assert.equal(defaultContributorGameRole({actor:empty,staff:{...empty,series:'unknown'}},'actor',false),undefined);
});

test('partial verification drops stale negatives and retains positive credits across both roles', () => {
  const unknown = {movie:'unknown',series:'unknown',game:'unknown'};
  const previous = {actor:empty,staff:{...empty,series:'available'}};
  const roles = mergePersonTabRoles(previous,{actor:unknown,staff:unknown});
  assert.deepEqual(roles.actor,{...unknown,game:'available'});
  assert.equal(roles.staff.series,'available');
  assert.equal(defaultContributorGameRole(roles,'actor',true),undefined);
});

test('a verified canonical redirect can restore Movies on an open Games page', async t => {
  const controller = new AbortController();
  t.after(() => controller.abort());
  const roles = {actor:{...empty,movie:'available'},staff:empty};
  const result = {key:'catalogue:42',requested_key:'catalogue:35014',roles,pending:false};
  t.mock.method(globalThis,'fetch',async () => Response.json(result));
  const painted = await new Promise(resolve => {
    contributorAvailability('contributors/person/catalogue%3A35014','catalogue:35014',controller.signal,resolve);
  });
  assert.deepEqual(painted,result);
  assert.equal(personSwitchVisibility(painted.roles,'actor','game',true).domain,true);
});

test('cold provider-only panels bound retries and stop on navigation', async t => {
  const timers = [];
  t.mock.method(globalThis,'setTimeout',fn => { timers.push(fn); return timers.length; });
  const fetch = t.mock.method(globalThis,'fetch',async () => new Response(null,{status:202}));
  const controller = new AbortController();
  const stopped = requestContributorPanel('/actors/tmdb:42',controller.signal);
  await Promise.resolve();
  await Promise.resolve();
  controller.abort();
  await assert.rejects(stopped,{name:'AbortError'});
  assert.equal(fetch.mock.callCount(),1);
  timers.length = 0;

  const pending = requestContributorPanel('/actors/tmdb:42',new AbortController().signal);
  for (let i=0;i<6;i++) {
    await new Promise(resolve => setImmediate(resolve));
    assert.equal(timers.length,1);
    timers.shift()();
  }
  await assert.rejects(pending,/still pending/);
  assert.equal(fetch.mock.callCount(),8);
});
