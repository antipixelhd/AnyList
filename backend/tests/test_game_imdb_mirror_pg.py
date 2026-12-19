"""Exercise the IMDb-first repair against an isolated catalogue and a tiny IGDB capture."""
import unittest
from datetime import timedelta

from sqlalchemy import select

import test_games_pg as fixture
from core.game_imdb_bindings import GameIMDbBindings
from core.game_imdb_enrichment import JOB, now
from core.game_imdb_local_mirror import run_imdb_first_pass
from core.game_title_candidates import candidate_scope
from models.catalogue import CatalogueEntity, CatalogueIdentity, MetadataSnapshot
from models.game_mapping import GameMappingGeneration, GameMappingReference
from test_game_imdb_fast_lanes import _make_mirror
from test_game_credit_sources import item, claim


@unittest.skipUnless(fixture.URL, 'Requires explicit disposable Games PostgreSQL')
class MirrorRepairTests(unittest.IsolatedAsyncioTestCase):
    cleanup = fixture.GamesDatabaseTests.cleanup

    async def asyncSetUp(self):
        await fixture.GamesDatabaseTests.asyncSetUp(self)

    async def test_reviewed_nonmatch_is_pair_scoped_and_expires(self):
        from types import SimpleNamespace
        from core.game_imdb_local_mirror import _reviewed_candidates
        refs = SimpleNamespace(imdb_generation='a', wiki_generation='b', wiki_is_complete=True)
        async with self.Session() as db:
            work = CatalogueEntity(kind='game', name='Same name', attributes={'game_class': 'game'})
            db.add(work)
            await db.flush()
            job = MetadataSnapshot(provider='imdb', kind=JOB, entity_id=work.id, external_id=str(work.id),
                coverage={'state': 'unmapped', 'reviewed_candidates': ['tt1'], 'reviewed_igdb_id': '10',
                          'dataset_generation': 'a', 'wiki_generation': 'b'},
                payload={'local_miss': {'local_revision': work.updated_at.isoformat()}},
                expires_at=now() + timedelta(days=1))
            db.add(job)
            await db.flush()
            self.assertEqual(await _reviewed_candidates(db, refs), {(work.id, '10', 'tt1')})
            refs.imdb_generation = 'new'
            self.assertFalse(await _reviewed_candidates(db, refs))
            refs.imdb_generation = 'a'
            job.expires_at = now() - timedelta(seconds=1)
            await db.flush()
            self.assertFalse(await _reviewed_candidates(db, refs))
            job.expires_at = now() + timedelta(days=1)
            work.updated_at = now() + timedelta(minutes=1)
            await db.flush()
            self.assertFalse(await _reviewed_candidates(db, refs))

    async def test_shared_edition_follows_only_the_reviewed_primary(self):
        from core.game_credit_projection import displayed_credits
        from core.game_imdb_bindings import shared_editions
        from core.game_imdb_coverage import coverage_query
        from core.game_imdb_enrichment import status, request
        from models.catalogue import CatalogueCredit
        async with self.Session() as db:
            base, sibling = [CatalogueEntity(kind='game', name=name, attributes={'game_class': 'game'})
                             for name in ('White', 'Blue')]
            person = CatalogueEntity(kind='person', name='Creator')
            db.add_all([base, sibling, person])
            await db.flush()
            for work, native in [(base, '10'), (sibling, '11')]:
                db.add(CatalogueIdentity(entity_id=work.id, namespace='igdb.game', external_id=native, source='igdb'))
            primary = CatalogueIdentity(entity_id=base.id, namespace='imdb.title', source='reviewed',
                external_id='tt123', evidence={'igdb_id': '10', 'title_type': 'videoGame'})
            db.add(primary)
            db.add(MetadataSnapshot(provider='imdb', kind='game_credit_shared', entity_id=sibling.id,
                external_id='11', payload={'igdb_id': '11', 'owner_igdb_id': '10', 'title_id': 'tt123'},
                coverage={'reviewed': True}))
            for work, state in [(base, 'complete'), (sibling, 'shared')]:
                db.add(MetadataSnapshot(provider='imdb', kind=JOB, entity_id=work.id, external_id=str(work.id),
                    coverage={'state': state}, expires_at=now() + timedelta(days=1)))
            for tid in ('tt123', 'tt456'):
                db.add(CatalogueCredit(work_id=base.id, contributor_id=person.id, provider='imdb_dataset',
                    role='writer', source_key=tid, attributes={'imdb_title_id': tid}))
            await db.flush()
            self.assertEqual((await db.execute(shared_editions(sibling.id))).one().owner_id, base.id)
            self.assertEqual(len(await displayed_credits(db, sibling.id)), 1)
            self.assertEqual((await request(db, sibling.id))['coverage'], 'complete')
            self.assertEqual((await status(db, sibling.id))['coverage'], 'complete')
            coverage = coverage_query().subquery()
            self.assertEqual(await db.scalar(select(coverage.c.detail).where(coverage.c.id == sibling.id)), 'tt123')
            primary.evidence = {**primary.evidence, 'mapping_state': 'quarantined'}
            await db.flush()
            self.assertIsNone(await db.scalar(shared_editions(sibling.id)))
            self.assertEqual(await displayed_credits(db, sibling.id), [])

    async def test_only_non_detail_jobs_retire_and_quarantine_is_preserved(self):
        from core.game_imdb_local_mirror import _primary_exclusions, _retire_non_detail_jobs
        games = [dict(id=i, name=f'Game {i}', game_type={'id': 0}) for i in range(10, 17)]
        games[2]['themes'] = [{'id': 42}]
        games[3]['platforms'] = [{'id': 34}]
        games[4]['platforms'] = [{'id': 34}, {'id': 6}]
        tmp, mirror = _make_mirror(games)
        self.addCleanup(tmp.cleanup)
        entries = {}
        async with self.Session() as db:
            for i, kind in enumerate(['port', 'dlc', 'game', 'game', 'game', 'expansion', 'game'], 10):
                work = CatalogueEntity(kind='game', name=f'Game {i}', attributes={'game_class': kind})
                db.add(work)
                await db.flush()
                entries[i] = (work.id, work.attributes)
                db.add(CatalogueIdentity(entity_id=work.id, namespace='igdb.game', external_id=str(i), source='igdb'))
                db.add(MetadataSnapshot(provider='imdb', kind=JOB, entity_id=work.id, external_id=str(work.id),
                    coverage={'state': 'conflict' if i == 10 else 'unresolved'}, lease_token='busy' if i == 11 else None))
                if i == 10:
                    db.add(CatalogueIdentity(entity_id=work.id, namespace='imdb.title', source='matched',
                        external_id='tt123', evidence={'igdb_id': '10', 'title_type': 'videoGame',
                                                     'mapping_state': 'quarantined'}))
            await db.commit()
            excluded = await _primary_exclusions(db, mirror, entries)
        self.assertEqual(set(excluded), {entries[i][0] for i in range(10, 14)})
        self.assertEqual(await _retire_non_detail_jobs(self.Session, excluded), 3)
        self.assertEqual(await _retire_non_detail_jobs(self.Session, excluded), 0)
        async with self.Session() as db:
            self.assertEqual((await db.scalar(select(CatalogueIdentity.evidence).where(
                CatalogueIdentity.external_id == 'tt123')))['mapping_state'], 'quarantined')

    async def test_quarantined_original_needs_live_and_mirror_agreement_against_later_port(self):
        stamp = now()
        title = {'title': 'Arcade game', 'id': 'tt7', 'year': 2017}
        game = dict(id=10, name=title['title'], slug='arcade-game', first_release_date=1483228800,
                    game_type={'id': 0}, platforms=[{'id': 6}])
        port = {**game, 'id': 12, 'first_release_date': 1609459200, 'game_type': {'id': 11},
                'parent_game': {'id': 10}, 'platforms': [{'id': 34}]}
        tmp, mirror = _make_mirror([game, port])
        self.addCleanup(tmp.cleanup)
        async with self.Session() as db:
            for source, scope in [('imdb', 'games'), ('wikidata', 'complete_wikidata_game_links')]:
                db.add(GameMappingGeneration(id=source, source=source, observed_at=stamp, active=True,
                                             coverage={'scope': scope}))
            await db.flush()
            db.add(GameMappingReference(generation='imdb', native='tt7', title=title['title'], year=2017))
            wiki = item('Q7', title['title'], {'P345': [claim('tt7')], 'P9043': [claim('12')]})
            db.add(GameMappingReference(generation='wikidata', native='Q7', title=title['title'],
                                        data={'value': wiki}, imdb_ids=['tt7'], igdb_ids=[12]))
            db.add(CatalogueIdentity(entity_id=self.base, namespace='igdb.game', external_id='10', source='igdb'))
            db.add(CatalogueIdentity(entity_id=self.base, namespace='imdb.title', external_id='tt7', source='matched',
                                     evidence={'igdb_id': '10', 'title_type': 'videoGame', 'mapping_state': 'quarantined'}))
            db.add(MetadataSnapshot(provider='imdb', kind=JOB, external_id=str(self.base), entity_id=self.base,
                                    coverage={'state': 'conflict'}))
            await db.commit()
        for expected in [0, 1]:
            result = await run_imdb_first_pass(self.Session, mirror.path, reconcile_only=True)
            self.assertEqual(result['stats'].get('revalidated', 0), expected)
            if not expected:
                async with self.Session() as db:
                    key = candidate_scope(title)[2]
                    db.add(MetadataSnapshot(provider='igdb', kind='game_title_candidates', external_id=f'v1:{key}',
                        payload={'complete': True, 'branches': [], 'rows': [game, port],
                                 'scope_fingerprint': 'fixture', 'scope_observations': {}},
                        fetched_at=stamp, expires_at=stamp + timedelta(days=1)))
                    await db.commit()

    async def test_only_unique_unclaimed_titles_bind_and_only_complete_misses_are_marked(self):
        stamp = now()
        games = [dict(id=i, name=n, first_release_date=1609459200, game_type={'id': 0},
                      slug=f'game-{i}', platforms=[{'id': 6, 'name': 'PC'}])
                 for i, n in enumerate(['Collision', 'Match', 'Unrelated', 'Protected', 'Pinned', 'Child'], 10)]
        games[-1].update(game_type={'id': 11}, parent_game={'id': 11})
        tmp, mirror = _make_mirror(games)
        self.addCleanup(tmp.cleanup)
        async with self.Session() as db:
            for source, scope in [('imdb', 'games'), ('wikidata', 'complete_wikidata_game_links')]:
                db.add(GameMappingGeneration(id=source, source=source, observed_at=stamp, active=True,
                                             coverage={'scope': scope}))
            await db.flush()
            for i, label in enumerate(['Collision', 'Match', 'Collision', 'Missing title', 'Pinned', 'Child'], 1):
                db.add(GameMappingReference(generation='imdb', native=f'tt{i}', title=label, year=2021))
            for g in games[:-1]:
                work = CatalogueEntity(kind='game', name=g['name'],
                    attributes={'game_class': 'game', 'igdb_id': str(g['id'])})
                db.add(work)
                await db.flush()
                db.add(CatalogueIdentity(entity_id=work.id, namespace='igdb.game',
                                         external_id=str(g['id']), source='igdb'))
                if g['id'] == 14:
                    db.add(CatalogueIdentity(entity_id=work.id, namespace='imdb.title', source='reviewed',
                        external_id='tt5', evidence={'igdb_id': '14', 'title_type': 'videoGame', 'reason': 'pinned'}))
                db.add(MetadataSnapshot(provider='imdb', kind=JOB, entity_id=work.id, external_id=str(work.id),
                    coverage={'state': 'conflict' if g['id'] == 14 else 'unresolved'},
                    lease_token='busy' if g['id'] == 13 else None))
            db.add(CatalogueIdentity(entity_id=self.base, namespace='steam.app', external_id='888', source='steam'))
            db.add(MetadataSnapshot(provider='imdb', kind=JOB, entity_id=self.base, external_id=str(self.base),
                                    error_code='identity_conflict'))
            title = {'title': 'Missing title', 'year': 2021}
            key = candidate_scope(title)[2]
            branches = [{'name': name, 'kind': kind, 'complete': True} for name, kind in
                        [('Missing title', 'exact'), ('Missing title', 'search'), ('Missing', 'keyword')]]
            db.add(MetadataSnapshot(provider='igdb', kind='game_title_candidates', external_id=f'v1:{key}',
                payload={'scope_key': key, 'branches': branches, 'rows': [], 'complete': True},
                fetched_at=stamp, expires_at=stamp + timedelta(days=1)))
            await db.commit()
        self.assertEqual((await GameIMDbBindings(self.Session).resolve(self.base))['status'], 'excluded')
        for attempt in range(3):
            await run_imdb_first_pass(self.Session, mirror.path, bind_batch_size=1, reconcile_only=True,
                                      confirmed_missing=frozenset({'tt4'}) if attempt else frozenset())
            async with self.Session() as db:
                bindings = dict((await db.execute(select(CatalogueIdentity.external_id, CatalogueIdentity.source)
                                .where(CatalogueIdentity.namespace == 'imdb.title'))).all())
                self.assertEqual(bindings, {'tt2': 'matched', 'tt5': 'reviewed'})
                jobs = {name: job for name, job in await db.execute(select(CatalogueEntity.name, MetadataSnapshot)
                        .join(MetadataSnapshot, MetadataSnapshot.entity_id == CatalogueEntity.id)
                        .where(MetadataSnapshot.kind == JOB))}
                self.assertEqual(jobs['Collision'].coverage['state'], 'unresolved')
                self.assertEqual(jobs['Unrelated'].coverage['state'], 'unmapped')
                self.assertEqual(jobs['Protected'].lease_token, 'busy')
                self.assertEqual(jobs['Pinned'].coverage['state'], 'mapped')
                self.assertEqual(jobs['Elden fixture'].coverage['reason'], 'steam_only')
                check = await db.scalar(select(MetadataSnapshot.coverage)
                    .where(MetadataSnapshot.kind == 'game_igdb_check'))
                self.assertEqual(check and check['state'], 'NO IGDB' if attempt else None)
                self.assertEqual(await db.scalar(select(MetadataSnapshot.external_id)
                    .where(MetadataSnapshot.kind == 'game_credit_parent')), 'tt6')
