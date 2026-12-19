import assert from 'node:assert/strict';
import {readFileSync} from 'node:fs';
import {stripTypeScriptTypes} from 'node:module';
import test from 'node:test';
const source=readFileSync(new URL('../src/lib/activity-feed.ts',import.meta.url),'utf8').replace("'./date-time'",JSON.stringify(new URL('../src/lib/date-time.ts',import.meta.url).href));
const {mergeActivityFeeds}=await import(`data:text/javascript;base64,${Buffer.from(stripTypeScriptTypes(source)).toString('base64')}`);

test('activity windows retain separate game/movie identities and deterministically merge recent cards',()=>{
  const movie={key:'1:7:day',created_at:'2026-10-21T10:00:00',media:{id:7,type:'movie'}};
  const game={key:'game:1:7:window',created_at:'2026-10-21T11:00:00',media:{id:7,type:'game'}};
  assert.deepEqual(mergeActivityFeeds([[movie],[game,game]]).map(row=>row.key),[game.key,movie.key]);
  assert.deepEqual(mergeActivityFeeds([[movie],[game]],1),[game]);
  assert.equal(mergeActivityFeeds([[game],[{...game,created_at:'2026-10-21T12:00:00'}]])[0].created_at,'2026-10-21T12:00:00');
});
