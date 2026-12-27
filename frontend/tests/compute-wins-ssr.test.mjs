import test from 'node:test';
import assert from 'node:assert/strict';
import { emptyStatistics, projectInitialStatistics } from '../src/lib/unified-statistics-data.ts';

test('projectInitialStatistics strips inactive section arrays for overview SSR', () => {
  const overview = {
    ...emptyStatistics('all'),
    genres: [{ key: 'action', label: 'Action', titles: 12 }],
    actors: [{ key: '1', label: 'Actor One', titles: 5 }],
    studios: [{ key: '2', label: 'Studio One', titles: 3 }],
    staff: [{ key: '3', label: 'Director One', titles: 4 }],
  };
  const payload = {
    status: 'ready',
    owner: true,
    following: false,
    follows_you: false,
    combine_lists: false,
    profile: { username: 'tester' },
    overview,
  };

  const projected = projectInitialStatistics(payload, 'overview');
  assert.ok(projected.overview);
  assert.equal('genres' in projected.overview, false);
  assert.equal('actors' in projected.overview, false);
  assert.equal('studios' in projected.overview, false);
  assert.equal('staff' in projected.overview, false);
  assert.equal(projected.overview.media_type, 'all');
  // Original object must remain unmutated
  assert.equal(payload.overview.genres.length, 1);
});

test('projectInitialStatistics preserves the active section array and drops others', () => {
  const overview = {
    ...emptyStatistics('movie'),
    genres: [{ key: 'drama', label: 'Drama', titles: 9 }],
    actors: [{ key: '1', label: 'Actor One', titles: 5 }],
    studios: [{ key: '2', label: 'Studio One', titles: 3 }],
    staff: [{ key: '3', label: 'Director One', titles: 4 }],
  };
  const payload = {
    status: 'ready',
    owner: false,
    following: false,
    follows_you: false,
    combine_lists: false,
    profile: { username: 'tester' },
    overview,
  };

  const projected = projectInitialStatistics(payload, 'actors');
  assert.deepEqual(projected.overview.actors, overview.actors);
  assert.equal('genres' in projected.overview, false);
  assert.equal('studios' in projected.overview, false);
  assert.equal('staff' in projected.overview, false);
});
