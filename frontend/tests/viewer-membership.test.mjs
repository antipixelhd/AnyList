import assert from 'node:assert/strict';
import test from 'node:test';
import {applyScreenMembership, ViewerMembership} from '../src/lib/viewer-membership.ts';

test('only matches covered canonical works at one owner revision', () => {
  const store = new ViewerMembership();
  const movies = {scope:'movie', revision:'7:2:4:1', rows:[[11,'movie','completed',9]]};
  store.publish('7', movies);
  assert.equal(store.screen('7'), undefined);
  assert.equal(store.screen('7','movie').members.get(11)[2], 'completed');
  store.publish('7', {scope:'series', revision:'7:2:5:1', rows:[[12,'series','watching',null]]});
  assert.equal(store.screen('7'), undefined);
  assert.equal(store.screen('7','movie'), undefined);
  store.publish('7', {...movies, revision:'7:2:5:1'});
  const snapshot = store.screen('7');
  const items = [{id:11,type:'movie'}, {id:12,type:'series'}, {id:13,type:'series'}];
  applyScreenMembership(items, snapshot);
  assert.deepEqual(items.map(item=>[item.list_status,item.score,item.editorDeferred]),
    [['completed',9,true],['watching',null,true],[null,null,true]]);
  assert.ok(items.every(item=>!('entry' in item)));
  store.clear();
  assert.equal(store.screen('7'), undefined);
  store.publish('8', movies);
  assert.equal(store.screen('8','movie'), undefined);
});
