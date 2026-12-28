"""Reproducible search work accounting against a disposable PostgreSQL schema.

Uses real routes/SQL and controlled provider payloads, not production credentials.
Example (PowerShell): set STATISTICS_TEST_DATABASE_URL to an anylist_test database;
python scripts/benchmark_search.py --output .local-design/search-browse/before.json
Provider delay is simulated; this is not a VPS or browser latency benchmark.
Profiles use standard curation, disable game relevance floors, or bypass personal curation.
--skip-contributor-relevance isolates the cost of bounded work verification;
it is a benchmark-only control, not an account preference.
"""
import argparse
import asyncio
import hashlib
import importlib
import inspect
import json
import os
import re
import statistics
import subprocess
import sys
import time
from collections import Counter
from contextlib import ExitStack
from contextvars import ContextVar
from functools import wraps
from datetime import datetime, timedelta, timezone
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT / 'backend'), str(ROOT / 'backend/tests')]
os.environ.setdefault('SECRET_KEY', 'benchmark-only')
os.environ.setdefault('DATABASE_URL', 'postgresql+asyncpg://test:test@localhost/test')

# Keep the on-disk fixture identity independent from the benchmark output.  A
# fixture is safe to reuse only when both the migration groups and the seed
# contract are unchanged.  The key deliberately includes the repository HEAD
# so a checkout with changed migration files cannot accidentally consume an
# older fixture.
FIXTURE_VERSION = 3
FIXTURE_CACHE_DIR = ROOT / '.local-design' / 'benchmark-fixtures'

_CASE_COMPONENTS = {
    'search': {'quick_local_titles', 'quick_local_names', 'quick_local_studio',
               'browse_local_movie', 'browse_local_series', 'game_browse_local',
               'movie_exact', 'combined_titles', 'default_sections', 'date_genre_score',
               'series_airing', 'series_returning', 'movie_upcoming', 'page_two'},
    'contributors': {'actor', 'crew', 'studio', 'negative_studio', 'people_combined',
                     'all_contributors', 'screen_actor_works', 'screen_crew_works',
                     'screen_studio_works', 'sparse_viewport'},
    'games': {'game_search', 'game_browse_pages', 'game_browse_newest', 'game_browse_genre_platform',
              'game_browse_timeline', 'game_browse_critic', 'game_details_cold', 'game_credits'},
    'lists': {'screen_list_movie', 'screen_list_series', 'screen_list_all',
              'screen_activity_profile'},
}


def select_setup_components(cases):
    """Return the migration/seed groups needed by the selected benchmark cases.

    An empty selection means the complete benchmark matrix, preserving the
    historical default.  The result is a stable tuple so callers and tests can
    compare setup plans without depending on set ordering.
    """
    selected = set(cases or ())
    if not selected:
        return ('search', 'contributors', 'games', 'lists', 'activity')
    components = [name for name, members in _CASE_COMPONENTS.items()
                  if selected.intersection(members)]
    if any(name.endswith('_activity_profile') for name in selected):
        components.append('activity')
    return tuple(dict.fromkeys(components))


def fixture_version_key(*, cases=None, local_titles=400, credit_works=80,
                        pipeline_people=2, seed_version=FIXTURE_VERSION,
                        repository_revision=None):
    """Build the content-addressed key for a reusable benchmark fixture."""
    if repository_revision is None:
        try:
            repository_revision = subprocess.check_output(
                ['git', 'rev-parse', 'HEAD'], cwd=ROOT, text=True,
                stderr=subprocess.DEVNULL).strip()
        except (OSError, subprocess.CalledProcessError):
            repository_revision = 'working-tree'
    migration_files = sorted((ROOT / 'backend' / 'migrations' / 'versions').glob('*.py'))
    migration_digest = hashlib.sha256(b''.join(
        path.name.encode() + b'\0' + path.read_bytes() for path in migration_files
    )).hexdigest()
    payload = {
        'version': seed_version,
        'revision': repository_revision,
        'alembic_migrations': migration_digest,
        'components': select_setup_components(cases),
        'cases': sorted(set(cases or ())),
        'local_titles': local_titles,
        'credit_works': credit_works,
        'pipeline_people': pipeline_people,
        # Include the seed implementation itself.  This catches edits made
        # before a commit, which are common while iterating on benchmarks.
        'seed_source': inspect.getsource(title) if 'title' in globals() else '',
    }
    return hashlib.sha256(json.dumps(payload, sort_keys=True).encode()).hexdigest()[:20]


# Short alias used by scripts and unit tests that treat this as a cache key.
fixture_key = fixture_version_key


def fixture_manifest_path(key):
    return FIXTURE_CACHE_DIR / f'{key}.json'

from core import (
    chronological_discovery,
    contributor_evidence,
    contributor_search,
    game_person_identity,
    game_imdb_discovery,
    game_imdb_person,
    tmdb,
)
from core.game_release_dates import VERSION as RELEASE_VERSION
from core.game_credit_roles import CREDIT_POLICY_VERSION
from dependencies import get_current_user, get_current_user_or_api_key, get_optional_user
from models import GlobalSettings, Media, User, UserProfileData
from models.show import Show
from models.base import MediaType
from models.catalogue import (
    CatalogueCredit,
    CatalogueEntity,
    CatalogueIdentity,
    CatalogueRelationship,
    CharacterAppearance,
    CharacterPerformance,
    ContributorEvidence,
    MetadataSnapshot,
    SteamPriceSnapshot,
)
from models.games import GameActivity, GameEntry, GameFavorite
from models.tracking import TrackedEntry, TrackingActivity
from models.users import UserSettings
from routers.games import router as games_router
from sqlalchemy import delete, event, or_, select
from alembic.migration import MigrationContext
from alembic.operations import Operations
from test_statistics_pg import StatisticsDatabaseTests


def title(identifier, kind='movie', *, search=False, future=False):
    value = {'id': identifier, 'title' if kind == 'movie' else 'name': f'Benchmark title {identifier}',
             'popularity': 80 if identifier % 4 else 2, 'vote_count': 500,
             'vote_average': 8, 'genre_ids': [99] if identifier % 7 == 0 else [18],
             'adult': False, 'original_language': 'en', 'origin_country': ['US'],
             'release_date' if kind == 'movie' else 'first_air_date': '2099-01-01' if future else '2026-10-01',
             'poster_path': '/fixture.jpg', 'status': 'Returning Series' if kind == 'tv' else 'Released'}
    if not search:
        value.update(runtime=10 if identifier % 6 == 0 else 100,
                     genres=[{'id': i, 'name': 'Documentary' if i == 99 else 'Drama'} for i in value['genre_ids']],
                     seasons=[{'season_number': 2, 'air_date': '2099-02-01'}],
                     next_episode_to_air={'season_number': 2, 'episode_number': 1, 'air_date': '2099-02-01'})
    return value


async def main(args):
    if not os.environ.get('STATISTICS_TEST_DATABASE_URL'):
        raise SystemExit('Set STATISTICS_TEST_DATABASE_URL to a disposable anylist_test database.')
    if args.critic_blocking_reference and (not args.case or 'game_browse_critic' not in args.case):
        raise SystemExit('--critic-blocking-reference requires --case game_browse_critic')
    if args.primary_blocking_reference and (not args.case or 'game_details_cold' not in args.case):
        raise SystemExit('--primary-blocking-reference requires --case game_details_cold')
    setup_components = select_setup_components(args.case)
    fixture_key_value = fixture_version_key(
        cases=args.case, local_titles=args.local_titles,
        credit_works=args.credit_works, pipeline_people=args.pipeline_people)
    manifest = fixture_manifest_path(fixture_key_value)
    if args.rebuild_fixture and manifest.exists():
        manifest.unlink()
    fixture_reused = bool(args.reuse_fixture and manifest.exists())
    if args.pipeline_people!=2 and args.case not in (['game_people_pipeline'],['game_people_pipeline_shared']):
        raise SystemExit('--pipeline-people requires one game_people_pipeline case')
    if args.concurrent_readers > 1 and (not args.case or
            not set(args.case) <= {'actor', 'crew', 'studio', 'negative_studio', 'people_combined',
                                   'all_contributors', 'screen_studio_works', 'sparse_viewport'}):
        raise SystemExit('--concurrent-readers requires explicit screen contributor or sparse_viewport cases')
    if args.verification_scheduler and (not args.case or not set(args.case) <= {
            'actor', 'crew', 'studio', 'negative_studio', 'people_combined', 'all_contributors'}):
        raise SystemExit('--verification-scheduler requires explicit screen contributor cases')
    studio_fixture = None
    if args.studio_fixture:
        if args.case != ['studio'] or not args.studio_query:
            raise SystemExit('--studio-fixture requires --case studio and --studio-query')
        capture = json.loads(Path(args.studio_fixture).read_text(encoding='utf-8'))
        studio_fixture = next(case for case in capture['cases'] if case['term'] == args.studio_query)
    if args.baseline_ref:
        if not re.fullmatch(r'[0-9a-fA-F]{7,40}', args.baseline_ref):
            raise SystemExit('--baseline-ref must be a local commit SHA')
        # Execute trusted repository source in this process only; never switch
        # branches or overwrite the user's checkout to compare revisions.
        for name in ('game_candidate_queries','game_browse_sources','game_title_candidates','game_imdb_discovery_source','game_imdb_discovery','game_credit_projection','media_details','game_statistics_facts','game_statistics','tmdb', 'discovery_policy', 'catalog_search', 'release_browse', 'browse',
                     'tracking_metadata', 'tracking_projection', 'activity', 'person_identities', 'game_imdb_person', 'game_contributor_works', 'game_person_images', 'contributor_evidence', 'studio_discovery', 'contributor_details', 'contributor_search'):
            module = importlib.import_module('core.' + name)
            process = await asyncio.to_thread(subprocess.run, ['git', 'show', f'{args.baseline_ref}:backend/core/{name}.py'],
                cwd=ROOT, check=False, capture_output=True, text=True, encoding='utf-8')
            if process.returncode and name=='game_candidate_queries':continue  # predates batching
            process.check_returncode()
            source = process.stdout
            exec(compile(source, module.__file__, 'exec'), module.__dict__)  # noqa: S102 -- trusted local revision, benchmark process only
    if args.case in (['game_people_pipeline'],['game_people_pipeline_shared']):
        from benchmark_game_pipeline import run
        await run(args)
        return
    cold_portfolios={'game_person_cold','game_company_cold'}
    if args.case and cold_portfolios.intersection(args.case):
        if not set(args.case)<=cold_portfolios:
            raise SystemExit('Run cold portfolio cases separately from cached/search cases.')
        from benchmark_game_portfolios import run
        await run(args)
        return
    fixture = StatisticsDatabaseTests()
    await fixture.asyncSetUp()
    # Local title queries read compact facts maintained by migration triggers.
    if 'search' in setup_components:
        async with fixture.engine.begin() as conn:
            def search_setup(sync):
                with Operations.context(MigrationContext.configure(sync)):
                    importlib.import_module('migrations.versions.mt156_screen_search_fast').upgrade()
            await conn.run_sync(search_setup)
    from core.config import settings as search_settings
    preview_cases = {'quick_local_titles', 'quick_local_names', 'quick_local_studio'}
    browse_previews = {'browse_local_movie', 'browse_local_series', 'game_browse_local'}
    preview = bool((preview_cases | browse_previews).intersection(args.case or ()))
    # Focused contributor-only runs do not need the 400-title media/game seed.
    # Keep game-person/company cases covered because they use those titles as
    # their work corpus.
    local_seed_cases = {'game_search', 'game_credits', 'game_details_cold',
                        'game_people_search', 'game_person_cached', 'game_person_status',
                        'game_person_roles', 'game_person_name_search', 'game_company_cached',
                        'game_company_availability', 'game_company_search',
                        'game_person_availability', 'person_tab_availability'}
    seed_local_titles = not args.case or bool(set(args.case).intersection(local_seed_cases)) \
        or bool({'search', 'games', 'lists'}.intersection(set(setup_components)))
    if preview and not (search_settings.local_contributor_search_enabled and search_settings.local_screen_search_enabled):
        raise ValueError('Quick local benchmarks require local screen and contributor search enabled')
    if search_settings.local_contributor_search_enabled and ('contributors' in setup_components or not args.case):
        from core.contributor_search_backfill import backfill
        from core.contributor_ranks import drain
        async with fixture.engine.begin() as conn:
            def contributor_setup(sync):
                with Operations.context(MigrationContext.configure(sync)):
                    for version in ('mt141_contributor_discovery', 'mt142_contributor_ranks', 'mt143_contributor_names'):
                        importlib.import_module('migrations.versions.' + version).upgrade()
                    if preview:
                        importlib.import_module('migrations.versions.mt144_quick_title_prefixes').upgrade()
            await conn.run_sync(contributor_setup)
        async with fixture.Session() as db:
            if preview:
                actor = await db.scalar(select(CatalogueEntity.id).where(CatalogueEntity.name == 'Fixture Actor'))
                db.add(CatalogueIdentity(entity_id=actor, namespace='tmdb.person', external_id='900004', source='tmdb'))
                work = await db.scalar(select(CatalogueEntity).where(CatalogueEntity.name == 'Fixture movie'))
                work.attributes = {'popularity':80, 'release_date':'2020-01-01', 'vote_count':500}
                db.add(CatalogueIdentity(entity_id=work.id, namespace='tmdb.movie', external_id='900005', source='tmdb'))
                if 'browse_local_series' in args.case:
                    series = CatalogueEntity(kind='series', name='Fixture series',
                        attributes={'popularity':80, 'first_air_date':'2020-01-01', 'vote_count':500})
                    db.add(series)
                    await db.flush()
                    db.add(CatalogueIdentity(entity_id=series.id, namespace='tmdb.series', external_id='900006', source='tmdb'))
                await db.commit()
            for label in ('work', 'credit'):
                last = 0
                while last is not None:
                    last, _ = await backfill(db, label, last)
        while await drain(fixture.Session):
            pass
    game_models = not args.case or {'game_details_cold', 'game_credits'}.intersection(args.case)
    contributor_models = not args.case or {'screen_actor_works', 'screen_crew_works', 'screen_studio_works'}.intersection(args.case)
    game_lists = not args.case or any(name.startswith('game_list') for name in args.case)
    activity = not args.case or any(name.endswith('_activity_profile') for name in args.case)
    if game_models or contributor_models or game_lists or activity or 'game_company_cached' in args.case:
        async with fixture.engine.begin() as conn:
            def read_model_setup(sync):
                versions = ['mt108_read_model_foundation', 'mt147_read_model_push_invalidation', 'mt145_contributor_tabs', 'mt148_read_model_push_all',
                            'mt150_read_model_field_scopes']
                if activity:
                    versions.extend(('mt124_activity_cards', 'mt125_activity_title_sources'))
                if game_lists:
                    versions.append('mt135_game_list_facts')
                if game_models:
                    versions.extend(('mt111_game_detail_sources', 'mt112_game_detail_dlc', 'mt113_game_dlc_cards'))
                if contributor_models:
                    versions.append('mt132_screen_contributor_credits')
                with Operations.context(MigrationContext.configure(sync)):
                    for version in versions:
                        importlib.import_module('migrations.versions.' + version).upgrade()

            await conn.run_sync(read_model_setup)
    if game_models or any(name.startswith('game_title_mapping') for name in args.case):
        # Mapping generations use the legacy metadata registry, so the common
        # statistics fixture's Base.create_all does not create these tables.
        # Install their real migration before timing either comparison arm.
        async with fixture.engine.begin() as conn:
            def mapping_setup(sync):
                with Operations.context(MigrationContext.configure(sync)):
                    importlib.import_module('migrations.versions.mt070_game_mapping_index').upgrade()
            await conn.run_sync(mapping_setup)
    samples = []
    counters = Counter()
    sql_patterns = {}
    current_case = ''
    search_generation = 0
    verification_observation = False
    series_stages = {}
    game_statistics_enabled=not args.case or any(name.startswith('game_statistics') for name in args.case)
    try:
        async with fixture.Session() as db:
            viewer = await db.get(User, fixture.user_id)
            viewer.games_access = True
            if args.case and 'game_person_review' in args.case:viewer.is_admin=True
            settings = UserSettings(user_id=viewer.id, tmdb_api_key='fixture-provider-key', preferences={})
            db.add(settings)
            search_viewers = [viewer]
            for index in range(1, args.concurrent_readers):
                reader = User(email=f'search-reader-{index}@example.test',
                    username=f'search-reader-{index}', api_key=f'benchmark-reader-{index}', games_access=True)
                db.add(reader)
                await db.flush()
                db.add_all([UserSettings(user_id=reader.id, tmdb_api_key='fixture-provider-key', preferences={}),
                    UserProfileData(user_id=reader.id)])
                search_viewers.append(reader)
            global_settings = await db.get(GlobalSettings, 1)
            global_settings.mdblist_api_key = 'fixture-mdb-key'
            if args.case and 'game_portraits' in args.case:global_settings.tmdb_api_key='fixture-provider-key'
            for index in range(args.local_titles if seed_local_titles else 0):
                db.add(Media(title=f'Benchmark title {900000 + index}', media_type=MediaType.movie,
                    tmdb_id=900000 + index, runtime=100, release_date='2026-10-01',
                    tmdb_data=title(900000 + index)))
            screen_ids=[]
            screen_person_id = None
            screen_studio_id = None
            if args.case and 'screen_studio_works' in args.case:
                studio = CatalogueEntity(kind='organization', name='Screen benchmark studio')
                db.add(studio)
                await db.flush()
                screen_studio_id = studio.id
                db.add(CatalogueIdentity(entity_id=studio.id, namespace='tmdb.company', external_id='9900020', source='tmdb'))
                works = [CatalogueEntity(kind='movie' if i % 2 == 0 else 'series',
                    name=f'Studio credit {i:03}', attributes={'release_date': f'{1950 + i % 50}-01-01'})
                    for i in range(args.credit_works)]
                db.add_all(works)
                await db.flush()
                db.add_all(CatalogueIdentity(entity_id=work.id, namespace=f'tmdb.{work.kind}', external_id=str(9930000 + i),
                    source='tmdb') for i, work in enumerate(works))
                db.add_all(CatalogueCredit(work_id=work.id, contributor_id=studio.id,
                    provider='tmdb', source_key='production', role='producer') for work in works)
            if args.case and any(name in args.case for name in ('screen_actor_works', 'screen_crew_works')):
                person = CatalogueEntity(kind='person', name='Screen benchmark contributor', image_url='https://example.test/actor.jpg')
                db.add(person)
                await db.flush()
                screen_person_id = person.id
                db.add(CatalogueIdentity(entity_id=person.id, namespace='tmdb.person', external_id='9900010', source='tmdb'))
                works = [CatalogueEntity(kind='series', name=f'Screen series {i:03}', attributes={
                    'release_date': f'{1950 + i % 50}-01-01',
                    'genres': [{'id':23,'name':'Talk Show'}] if i % 22 == 0 else [{'id':18,'name':'Drama'}],
                }) for i in range(args.credit_works)]
                db.add_all(works)
                await db.flush()
                for i, work in enumerate(works):
                    db.add(CatalogueIdentity(entity_id=work.id, namespace='tmdb.series', external_id=str(9910000 + i), source='tmdb'))
                    if i % 22 == 11:
                        db.add(MetadataSnapshot(provider='tvdb',kind='series',external_id=str(9920000+i),entity_id=work.id,
                            payload={'genres':[{'id':23,'name':'Talk Show'}]}))
                    for role in ('actor', 'director'):
                        db.add(CatalogueCredit(work_id=work.id, contributor_id=person.id,
                            provider='tmdb', source_key=role, role=role, character_label='Lead' if role=='actor' else None))
                from models.screen_appearances import ScreenActorAppearance
                db.add_all(ScreenActorAppearance(series_id=9910000 + i, person_id=9900010, projection={
                    'poster':'/season-fixture.jpg',
                    'seasons':[
                        {'label':'Season 2','date':f'{1975 + i % 50}-02-03','roles':['Lead'],'role_keys':['lead']},
                        {'label':'Season 4','date':f'{1977 + i % 50}-03-01','roles':['Lead','Guest']},
                    ],
                }) for i in range(0,args.credit_works,2))
            if args.case and any(name.startswith(('screen_list_', 'screen_activity_')) for name in args.case):
                screen=[Media(title=f'Library {i:05}',media_type=MediaType.series if i%2 else MediaType.movie,
                    tmdb_id=500000+i,poster_path='/fixture.jpg',release_date=f'{2000+i%26}-01-01',
                    tmdb_data={'genres':[{'name':'Adventure' if i%2 else 'Comedy'}]}) for i in range(args.local_titles)]
                db.add_all(screen)
                await db.flush()
                screen_ids=[row.id for row in screen]
                db.add_all([TrackedEntry(user_id=viewer.id,media_id=identifier,
                    status=('watching','completed','paused','dropped','planning')[i%5],
                    manual_score=8 if i%3 else None,progress=i%20 if i%2 else 0)
                    for i,identifier in enumerate(screen_ids)])
                if 'screen_activity_profile' in args.case:
                    db.add_all([TrackingActivity(user_id=viewer.id,media_id=screen[i].id,
                        status='watching',score=7,created_at=datetime(2026,10,1+i),
                        payload={'window_key':f'season:{i}','season_completion_id':i,
                                 'episode_order':'tmdb:aired','season_number':1,'finished_seasons':[1],
                                 'rating_changed':True,'rating_first':True}) for i in range(1,min(len(screen),25),2)])
            first_game=None
            role_work_ids=[]
            children_base=None
            game_contributor_id=None
            game_company_id=None
            availability_evidence=None
            if not args.case or any(name.startswith(('game_contributor','game_people','game_person','game_company'))
                                    or name=='person_tab_availability' for name in args.case):
                performer=CatalogueEntity(kind='person',name='Game works performer')
                db.add(performer);await db.flush();game_contributor_id=performer.id
                if args.case and any(name in args.case for name in ('game_company_cached','game_company_availability','game_company_search')):
                    company=CatalogueEntity(kind='organization',name='Portfolio company')
                    db.add(company);await db.flush();game_company_id=company.id
                    db.add(CatalogueIdentity(entity_id=company.id,namespace='igdb.company',external_id='7000000',source='igdb'))
                    stamp=datetime.now(timezone.utc).replace(tzinfo=None)
                    db.add(MetadataSnapshot(provider='igdb',kind='game_company_job',external_id='7000000',entity_id=company.id,
                        coverage={'state':'complete','complete':True,'received':1000,'total':1000,'generation':'cached'},
                        payload={'raw_company_evidence':'COMPANY_RAW_SENTINEL '*50000},fetched_at=stamp,expires_at=stamp+timedelta(days=7)))
                    from core.contributor_availability import STUDIO_TAB_SNAPSHOT
                    db.add(MetadataSnapshot(provider='anylist',kind=STUDIO_TAB_SNAPSHOT,
                        external_id=f'catalogue:{company.id}',entity_id=company.id,payload={'studio.game':'available'}))
                if not args.case or any(name.startswith('game_person') or name=='person_tab_availability' for name in args.case):
                    db.add(CatalogueIdentity(entity_id=performer.id,namespace='imdb.person',external_id='nm8000000',source='imdb'))
                    stamp=datetime.now(timezone.utc).replace(tzinfo=None)
                    db.add_all([
                        MetadataSnapshot(provider='imdb',kind='game_person_job',external_id='nm8000000',entity_id=performer.id,
                            coverage={'state':'complete','complete':True,'received':1000,'total':1000},
                            payload={'private_source_evidence':'SOURCE_EVIDENCE_SENTINEL '*50000},expires_at=stamp+timedelta(days=30)),
                        MetadataSnapshot(provider='imdb',kind='game_person_credits',external_id='nm8000000',entity_id=performer.id,
                            payload={'profile':{'biography':'Benchmark cached biography.'},'generation':'fixture',
                                'identity_bridge':{'version':game_person_identity.VERSION,
                                    'state':'unresolved','next_check_at':(stamp+timedelta(days=7)).isoformat()},
                                'index_generation':'fixture','index_pages':20,'index_titles':1000},
                            coverage={'person_version':game_imdb_person.VERSION,'credit_policy_version':CREDIT_POLICY_VERSION,'source_complete':True,'state':'partial','projection_revision':'fixture-v1','binding_revision':None,
                                'source_games':1000,'mapped_games':0,'unmapped_games':1000},fetched_at=stamp,expires_at=stamp+timedelta(days=30))])
                    # This case measures an already cached discovery attempt,
                    # including unresolved external identities, not first admission.
                    db.add(MetadataSnapshot(provider='imdb',kind='game_person_discovery',external_id='nm8000000',
                        entity_id=performer.id,payload={'generation':'fixture','page':20,'offset':0,'processed':1000},
                        coverage={'state':'complete','complete':True,'received':1000,'matcher_version':game_imdb_discovery.VERSION},fetched_at=stamp,expires_at=stamp+timedelta(days=1)))
                    for page in range(20):
                        db.add(MetadataSnapshot(provider='imdb',kind='game_person_index',external_id=f'nm8000000:fixture:{page}',
                            entity_id=performer.id,coverage={'page':page},payload={'titles':[{'id':f'tt{page*50+i}',
                                'title':f'Review game {page*50+i:04}','year':2024,'roles':['actor'],'position':page*50+i} for i in range(50)]}))
                        db.add(MetadataSnapshot(provider='imdb',kind='game_person_page',external_id=f'nm8000000:fixture:{page}',
                            entity_id=performer.id,coverage={'page':page},payload={'rows':[{'title':{'id':f'tt{page*50+i}',
                                'titleType':{'id':'videoGame'},'titleText':{'text':'SOURCE_EVIDENCE_SENTINEL '*30}},
                                'category':{'id':'actor'}} for i in range(50)]}))
            for index in range(args.local_titles if seed_local_titles else 0):
                game = CatalogueEntity(kind='game', name=f'Benchmark game {index:05}', attributes={
                    'game_class': 'game', 'release_date': f'{2000 + index % 26}-01-01',
                    'genres': ['Adventure' if index % 2 else 'Role-playing (RPG)']})
                db.add(game)
                await db.flush()
                if first_game is None:first_game=game
                if len(role_work_ids)<100:role_work_ids.append(game.id)
                if game_statistics_enabled:
                    performer=CatalogueEntity(kind='person',name=f'Statistics performer {index:05}')
                    db.add(performer);await db.flush()
                    db.add(CatalogueCredit(work_id=game.id,contributor_id=performer.id,provider='imdb',
                        source_key=f'statistics-credit-{index}',role='actor',attributes={'evidence':'STATS_RAW_SENTINEL '*2048}))
                if game_contributor_id:
                    db.add(CatalogueCredit(work_id=game.id,contributor_id=game_contributor_id,
                        provider='wikidata',source_key=f'game-works-{index}',role='voice_actor',
                        character_label=f'Character {index}',attributes={'statement':'evidence '*2048}))
                if game_company_id:
                    db.add(CatalogueCredit(work_id=game.id,contributor_id=game_company_id,
                        provider='igdb',source_key=f'company-work-{index}',role='developer',attributes={'source_record':'evidence '*2048}))
                db.add(GameEntry(user_id=viewer.id, work_id=game.id,
                    status=['planning', 'playing', 'completed', 'paused', 'dropped'][index % 5],
                    total_seconds=index * 3600, score=8 if index % 3 else None))
                if args.case and 'game_children' in args.case:
                    if children_base is None:children_base=game.id
                    child=CatalogueEntity(kind='game',name=f'Child {index:05}',description='Synopsis '*200,
                        attributes={'game_class':'expansion' if index%2==0 else 'dlc','release_date':f'{2000+index%26}-01-01'})
                    db.add(child);await db.flush()
                    db.add(CatalogueRelationship(source_id=child.id,target_id=children_base,relation=child.attributes['game_class'],provider='igdb'))
                if not args.case or any(name=='game_search' or name.startswith('game_browse') for name in args.case):
                    db.add(CatalogueIdentity(entity_id=game.id, namespace='igdb.game', external_id=str(8000000+index), source='igdb'))
                if args.case and any(name.startswith('game_favorites') for name in args.case):
                    db.add(GameFavorite(user_id=viewer.id, work_id=game.id, position=index))
                if args.case and any(name.startswith('game_activity') for name in args.case):
                    observed = datetime(2026, 10, 20, 12,tzinfo=timezone.utc).replace(tzinfo=None)+timedelta(seconds=index)
                    db.add(GameActivity(user_id=viewer.id, work_id=game.id, status='playing', created_at=observed,
                        payload={'window_started_at': observed.isoformat(), 'status_changed': True}))
            if not args.case or 'game_credits' in args.case:
                credit_work=first_game
                if credit_work is None or game_contributor_id:
                    # Keep the 30-person projection fixture independent of the
                    # contributor stress fixture when cases run together.
                    credit_work=CatalogueEntity(kind='game',name='Credit benchmark',attributes={'game_class':'game'})
                    db.add(credit_work);await db.flush()
                people=[CatalogueEntity(kind='person',name=f'Fixture game actor {i}') for i in range(30)]
                characters=[CatalogueEntity(kind='character',name=f'Fixture character {i}') for i in range(100)]
                db.add_all(people+characters);await db.flush()
                credits=[CatalogueCredit(work_id=credit_work.id,contributor_id=person.id,provider='wikidata',
                    source_key=f'fixture-{i}',role='voice_actor',role_label='Voice actor',
                    attributes={'languages':['en'],'statement':{'evidence':'fixture '*1024}}) for i,person in enumerate(people)]
                appearances=[CharacterAppearance(work_id=credit_work.id,character_id=character.id,provider='igdb') for character in characters]
                db.add_all(credits+appearances);await db.flush()
                db.add_all([CharacterPerformance(work_id=credit_work.id,credit_id=credits[i//3].id,
                    appearance_id=appearances[i].id,language='en',source='wikidata') for i in range(90)])
                game_credits_id=credit_work.id
            portrait_ids=[]
            if args.case and 'game_portraits' in args.case:
                for index in range(8):
                    person=CatalogueEntity(kind='person',name=f'Portrait performer {index}',protected_fields=[])
                    db.add(person);await db.flush();portrait_ids.append(person.id)
                    db.add(CatalogueIdentity(entity_id=person.id,namespace='imdb.person',external_id=f'nm{7000000+index}',source='imdb'))
                    if index<4:db.add(CatalogueIdentity(entity_id=person.id,namespace='tmdb.person',external_id=str(7000000+index),source='reviewed'))
            if args.case and 'game_time_to_beat' in args.case:
                game=first_game
                game.attributes={**game.attributes,'igdb_id':'9000000','completion_estimates':{'source':'igdb',
                    'source_game_id':'9000000','samples':25,'main_story_seconds':3600,'main_sides_seconds':7200,'completionist_seconds':10800}}
                db.add(CatalogueIdentity(entity_id=first_game.id,namespace='igdb.game',external_id='9000000',source='igdb'))
                stamp=datetime.now(timezone.utc).replace(tzinfo=None)
                db.add(MetadataSnapshot(provider='igdb',kind='game_estimate_job',external_id=str(first_game.id),entity_id=first_game.id,
                    coverage={'state':'complete','complete':True,'source_game_id':'9000000'},
                    payload={'raw_estimates':'TIME_EVIDENCE_SENTINEL '*50000},expires_at=stamp+timedelta(days=30)))
            if args.case and 'game_offers' in args.case:
                from core.config import settings as provider_settings
                profile=await db.scalar(select(UserProfileData).where(UserProfileData.user_id==viewer.id));profile.country='GB'
                db.add(CatalogueIdentity(entity_id=first_game.id,namespace='steam.app',external_id='9000000',source='igdb'))
                stamp=datetime.now(timezone.utc).replace(tzinfo=None)
                db.add(MetadataSnapshot(provider='itad',kind='price',external_id='9000000:GB',entity_id=first_game.id,
                    fetched_at=stamp,expires_at=stamp+timedelta(hours=6),payload={'raw':'OFFER_JOB_SENTINEL '*50000}))
                for country,currency in [('GB','GBP'),('DE','EUR'),('US','USD')]:
                    db.add(SteamPriceSnapshot(work_id=first_game.id,steam_app_id='9000000',country=country,
                        current={'currency':currency,'amountInt':599},historical_low={'currency':currency,'amountInt':299},
                        historical_low_at='2024-01-01',url='https://store.steampowered.com/app/9000000/',
                        payload={'raw':'OFFER_PRICE_SENTINEL '*50000}))
            if args.case and 'game_ratings' in args.case:
                if not await db.scalar(select(CatalogueIdentity.id).where(CatalogueIdentity.entity_id==first_game.id,
                        CatalogueIdentity.namespace=='steam.app')):
                    db.add(CatalogueIdentity(entity_id=first_game.id,namespace='steam.app',external_id='9000000',source='igdb'))
                first_game.attributes={**first_game.attributes,'game_ratings':{'steam_app_id':'9000000',
                    'all_time':{'positive':900,'negative':100,'total':1000,'percentage':90},
                    'recent':{'positive':80,'negative':20,'total':100,'percentage':80},
                    'critic':{'score':94,'source':'steam_store','platform':'PC','url':None}}}
                stamp=datetime.now(timezone.utc).replace(tzinfo=None)
                for part in ('ratings_job','rating_all_time','rating_recent','rating_critic'):
                    db.add(MetadataSnapshot(provider='steam',kind=f'game_{part}',external_id=str(first_game.id),entity_id=first_game.id,
                        coverage={'state':'complete','complete':True,'steam_app_id':'9000000'},
                        payload={'raw':'RATING_EVIDENCE_SENTINEL '*50000},expires_at=stamp+timedelta(hours=6)))
            if args.case and 'game_info' in args.case:
                if not await db.scalar(select(CatalogueIdentity.id).where(CatalogueIdentity.entity_id==first_game.id,
                        CatalogueIdentity.namespace=='steam.app')):
                    db.add(CatalogueIdentity(entity_id=first_game.id,namespace='steam.app',external_id='9000000',source='igdb'))
                first_game.attributes={**first_game.attributes,'game_info':{'steam_app_id':'9000000','age_ratings':[
                    {'board':'USK','region':'Germany','rating':'16','source':'steam','descriptors':[]}],
                    'requirements':{'platform':'PC','source':'steam','minimum':[{'label':'Memory','value':'12 GB RAM'}],'recommended':[]}}}
                stamp=datetime.now(timezone.utc).replace(tzinfo=None)
                for kind in ('game_info_job','game_store_info'):
                    db.add(MetadataSnapshot(provider='steam',kind=kind,external_id=str(first_game.id),entity_id=first_game.id,
                        coverage={'state':'complete','complete':True,'steam_app_id':'9000000'},
                        payload={'raw':'STORE_INFO_SENTINEL '*50000},expires_at=stamp+timedelta(days=7)))
            if args.case and 'game_metadata' in args.case:
                from core.catalogue_normalize import GAME_ARTWORK_VERSION
                first_game.attributes={**first_game.attributes,'igdb_id':'9000000'}
                db.add(CatalogueIdentity(entity_id=first_game.id,namespace='igdb.game',external_id='9000000',source='igdb'))
                stamp=datetime.now(timezone.utc).replace(tzinfo=None)
                db.add(MetadataSnapshot(provider='igdb',kind='game',external_id='9000000',entity_id=first_game.id,
                    fetched_at=stamp,expires_at=stamp+timedelta(days=7),coverage={'primary_complete':True,'characters_complete':True,'release_precision_version':RELEASE_VERSION,'artwork_policy_version':GAME_ARTWORK_VERSION},
                    payload={'raw':'PRIMARY_METADATA_SENTINEL '*50000}))
            if args.case and 'game_details_cold' in args.case:
                first_game.attributes={**first_game.attributes,'igdb_id':'9000000'}
                db.add(CatalogueIdentity(entity_id=first_game.id,namespace='igdb.game',external_id='9000000',source='igdb'))
            if args.case and {'game_person_availability','person_tab_availability'}.intersection(args.case):
                from core.contributor_availability import TAB_SNAPSHOT, movie_job
                from core.game_imdb_bindings import revision
                db.add(CatalogueIdentity(entity_id=game_contributor_id,namespace='tmdb.person',external_id='7000000',source='tmdb'))
                key,config=movie_job('actor',7000000)
                availability_evidence={'kind':key[0],'native_id':key[1],'variant':key[2],'config':config,
                    'payload':{'domain_availability':{'actor':{'movie':'available','series':'empty'},
                        'staff':{'movie':'empty','series':'empty'}},
                        'raw_movie_credits':'MOVIE_EVIDENCE_SENTINEL '*50000},
                    'expires_at':datetime.now(timezone.utc).replace(tzinfo=None)+timedelta(days=1),'attempts':0,'next_attempt_at':None}
                db.add(ContributorEvidence(**availability_evidence))
                if 'person_tab_availability' in args.case:
                    db.add(MetadataSnapshot(provider='anylist',kind=TAB_SNAPSHOT,external_id=str(game_contributor_id),
                        entity_id=game_contributor_id,payload={'actor.movie':'available','actor.series':'empty',
                            'actor.game':'available','staff.movie':'empty','staff.series':'empty','staff.game':'empty'}))
                await db.flush()
                component=await db.scalar(select(MetadataSnapshot).where(MetadataSnapshot.kind=='game_person_credits',MetadataSnapshot.external_id=='nm8000000'))
                component.coverage={**component.coverage,'binding_revision':await revision(db),
                    'role_coverage':{'actor':{'source':args.local_titles,'unmapped':0},
                        'staff':{'source':0,'unmapped':0}}}
            await db.commit()
        fixture.app.include_router(games_router)
        if args.case and 'game_title_mapping' in args.case:
            from core.game_browse_sources import GameBrowseSources
            from core.game_imdb_discovery_source import GameIMDbDiscoverySource
            mapping_sources=GameBrowseSources(fixture.Session)
            async def mapping_igdb(endpoint,query):
                counters['provider_requests']+=1
                counters['igdb_title_requests']+=1
                await asyncio.sleep(args.provider_delay_ms/1000)
                return [{'id':9000999,'name':'Benchmark mapping game','slug':'benchmark-mapping-game',
                    'game_type':{'id':0},'first_release_date':1506038400}]
            mapping_sources.igdb=mapping_igdb
            mapping_service=GameIMDbDiscoverySource(fixture.Session,sources=mapping_sources)
            mapping_service.explicit_page=AsyncMock(return_value={'outcomes':[{'id':'tt9000999','status':'unmapped'}],'stale':False})
            @fixture.app.get('/tracking/benchmark/game-title-mapping')
            async def mapping_route():
                result=await mapping_service.page(['tt9000999'],titles={'tt9000999':{
                    'id':'tt9000999','title':'Benchmark mapping game','year':2017}})
                outcome=result['outcomes'][0]
                if outcome['status']!='verified' or outcome['igdb_id']!=9000999 or not outcome['evidence']['retrieval_complete']:
                    raise RuntimeError('Title mapping lost exact identity or retrieval completeness')
                return {'results':[{'id':outcome['igdb_id'],'type':'game','title':'Benchmark mapping game'}],
                    'method':outcome['binding_source'],'complete':True}
        if args.case and 'game_title_mapping_deep' in args.case:
            from core.game_browse_sources import GameBrowseSources
            from core.game_imdb_discovery_source import GameIMDbDiscoverySource
            deep_sources=GameBrowseSources(fixture.Session)
            async def deep_igdb(endpoint,query):
                counters['provider_requests']+=1
                counters['igdb_title_requests']+=1
                await asyncio.sleep(args.provider_delay_ms/1000)
                return [{'id':9000998,'name':'Benchmark undated game','slug':'benchmark-undated-game','game_type':{'id':0},
                    'external_games':[{'uid':'9000998','external_game_source':{'name':'Steam'}}],
                    'involved_companies':[{'id':9,'developer':True,'company':{'id':9,'name':'Benchmark Studio'}}]}]
            async def deep_http(provider,method,url,**kwargs):
                counters['provider_requests']+=1
                counters[f'{provider}_support_requests']+=1
                await asyncio.sleep(args.provider_delay_ms/1000)
                if provider=='steam':
                    return {'9000998':{'success':True,'data':{'steam_appid':9000998,'type':'game','name':'Benchmark undated game',
                        'developers':['Benchmark Studio'],'detailed_description':'Take control of Chelsea Williams in this game.'}}}
                return {'data':{'title':{'id':'tt9000998','titleText':{'text':'Benchmark undated game'},'titleType':{'id':'videoGame'},
                    'releaseYear':None,'credits':{'total':1,'pageInfo':{'hasNextPage':False,'endCursor':None},'edges':[{'node':{
                        'name':{'id':'nm9000998','nameText':{'text':'Benchmark Performer'}},'category':{'id':'actress'},
                        'characters':[{'name':'Chelsea Williams'}]}}]}}}}
            deep_sources.igdb=deep_igdb
            deep_sources.api.http=SimpleNamespace(request=deep_http,session_factory=fixture.Session,client=None)
            deep_service=GameIMDbDiscoverySource(fixture.Session,sources=deep_sources)
            deep_service.explicit_page=AsyncMock(return_value={'outcomes':[{'id':'tt9000998','status':'unmapped'}],'stale':False})
            @fixture.app.get('/tracking/benchmark/game-title-mapping-deep')
            async def deep_mapping_route():
                result=await deep_service.page(['tt9000998'],titles={'tt9000998':{'id':'tt9000998','title':'Benchmark undated game','year':None}})
                outcome=result['outcomes'][0]
                if outcome['status']!='verified' or outcome['igdb_id']!=9000998 or not outcome['evidence']['candidates'][0].get('corroboration'):
                    raise RuntimeError('Undated mapping lost independent corroboration')
                return {'results':[{'id':9000998,'type':'game','title':'Benchmark undated game'}],'method':'corroborated','complete':True}
        if not args.case or any(case in args.case for case in ('game_credits','game_details_cold')):
            from routers.catalogue import router as catalogue_router
            fixture.app.include_router(catalogue_router,prefix='/tracking')
        fixture.viewer = viewer  # Optional-auth catalogue routes use the same approved fixture.
        if game_statistics_enabled:
            from core import game_statistics
            await game_statistics.run_due(fixture.Session)
        request_viewer = ContextVar('benchmark_search_viewer', default=viewer)
        fixture.app.dependency_overrides[get_current_user] = lambda: request_viewer.get()
        fixture.app.dependency_overrides[get_current_user_or_api_key] = lambda: request_viewer.get()
        fixture.app.dependency_overrides[get_optional_user] = lambda: request_viewer.get()

        def sql_start(conn, cursor, statement, parameters, context, many):
            context.benchmark_started = time.perf_counter()
            counters['db_reads' if statement.lstrip().upper().startswith(('SELECT', 'WITH')) else 'db_writes'] += 1
            normalized = re.sub(r'\s+', ' ', statement).strip()
            identity = hashlib.sha256(normalized.encode()).hexdigest()[:12]
            context.benchmark_identity = identity
            sql_patterns[identity] = normalized
            counters['sql:' + identity] += 1

        def sql_end(conn, cursor, statement, parameters, context, many):
            elapsed = (time.perf_counter() - context.benchmark_started) * 1000
            counters['db_ms'] += elapsed
            counters['sql_ms:' + context.benchmark_identity] += elapsed

        async def provider(client, url, headers, params, retries):
            counters['provider_requests'] += 1
            counters['provider:' + url.removeprefix(tmdb.TMDB_BASE)] += 1
            if current_case == 'provider_failure':
                raise tmdb.TMDBUnavailable('Controlled provider outage')
            path = url.removeprefix(tmdb.TMDB_BASE + '/').split('/')
            # Deterministic ordinary provider variation, identical across arms.
            native = 0
            if path[0] == 'person':
                native = int(path[1])
            elif path[0] == 'discover':
                native = int(str((params or {}).get('with_companies') or '0').split('|')[0])
            delay = args.provider_delay_ms + (native % 4) * args.provider_jitter_ms
            await asyncio.sleep(delay / 1000)
            if studio_fixture and path == ['search', 'company']:
                return {'total_pages': 1, 'results': [{'id': row['native'], 'name': row['name'],
                    'logo_path': row['image']} for row in studio_fixture['candidates']]}
            if studio_fixture and path[0] == 'discover':
                candidate = next(row for row in studio_fixture['candidates'] if row['native'] == native)
                kind = 'movie' if path[1] == 'movie' else 'series'
                media_type = 'movie' if kind == 'movie' else 'tv'
                first = [row for row in candidate['first']['works'] if row['media_type'] == media_type]
                full = [row for row in candidate['full']['works'] if row['media_type'] == media_type]
                page = int((params or {}).get('page', 1))
                return {'page': page, 'total_pages': 2 if candidate['first']['pages'][kind] else 1 if first else 0,
                    'results': first if page == 1 else full[len(first):]}
            if current_case == 'series_resolve' and path[:2] == ['tv', '9900001']:
                if len(path) > 2 and path[2] == 'season':
                    number = int(path[3])
                    return {'episodes': [{'id': 9910000 + number * 100 + episode,
                        'episode_number': episode, 'name': f'Episode {number}.{episode}',
                        'air_date': '2020-01-01', 'runtime': 45} for episode in range(1, 9)]}
                return {'id': 9900001, 'name': 'Cold twelve-season series', 'overview': 'Complete synopsis',
                    'status': 'Ended', 'first_air_date': '2020-01-01', 'genres': [],
                    'number_of_seasons': 12, 'number_of_episodes': 96,
                    'seasons': [{'season_number': number, 'episode_count': 8} for number in range(1, 13)]}
            if current_case=='game_portraits':
                identifier=int(path[1].removeprefix('nm'))
                person={'id':identifier,'profile_path':'/portrait.jpg' if identifier%2==0 else None}
                return {'person_results':[person]} if path[0]=='find' else person
            if path[:2] == ['watch', 'providers']:
                return {'results': [{'provider_id': 8, 'provider_name': 'Fixture service'}]}
            params = params or {}
            page = int(params.get('page', 1))
            if current_case == 'screen_studio_works':
                if path == ['company', '9900020']:
                    return {'id': 9900020, 'name': 'Screen benchmark studio', 'headquarters': 'Burbank'}
                if path[0] == 'discover':
                    kind = path[1]
                    rows = [dict(title(9940000 + i, kind, search=True),
                        **{'release_date' if kind == 'movie' else 'first_air_date': f'{2025 - i:04}-02-01'})
                        for i in range(20)]
                    return {'results': rows, 'total_pages': 1}
            if path[0] == 'search' and path[1] in ('person', 'company'):
                if current_case.startswith('game_people'):
                    return {'total_pages':1,'results':[]}
                return {'total_pages': 1, 'results': [
                    {'id': 700000 + i, 'name': f'Benchmark {i}', 'known_for_department': 'Directing' if current_case == 'crew' or (current_case in ('people_combined', 'all_contributors') and i % 2) else 'Acting',
                     'popularity': 80, 'known_for': [dict(title(1000 + i, search=True), media_type='movie')],
                     'logo_path': '/logo.jpg'} for i in range(8)]}
            if path[0] == 'person':
                if native == 9900010:
                    series = [dict(title(9910000 + i, 'tv', search=True), media_type='tv',
                        genre_ids=[] if i % 11 == 0 else [18]) for i in range(args.credit_works)]
                    return {'id': native, 'name': 'Screen benchmark contributor', 'combined_credits': {
                        'cast':[dict(row,character='Lead') for row in series],
                        'crew':[dict(row,job='Director') for row in series]}}
                return {'id': int(path[1]), 'combined_credits': {
                    'cast': [{**title(1000 + i, search=True), 'media_type': 'movie'} for i in range(args.credit_works)],
                    'crew': [{**title(1000 + i, search=True), 'media_type': 'movie', 'job': 'Director'} for i in range(args.credit_works)]}}
            if path[0] in ('search', 'discover'):
                if current_case == 'empty_query' or (current_case == 'negative_studio' and path[0] == 'discover'):
                    return {'page': page, 'total_pages': 0, 'results': []}
                kind = 'tv' if path[1] == 'tv' else 'movie'
                if current_case.startswith('auto_'):
                    if current_case == 'auto_combined_established' and kind == 'tv':
                        return {'page': page, 'total_pages': 1, 'results': []}
                    row = title(880001, kind, search=True)
                    row['title' if kind == 'movie' else 'name'] = 'Fallback Target'
                    row['popularity'] = 80 if current_case == 'auto_separate_empty' and kind == 'tv' else 1
                    row['vote_count'] = 10000 if current_case == 'auto_combined_established' else 0
                    return {'page': page, 'total_pages': 1, 'results': [row]}
                future = str(params.get('primary_release_date.gte') or params.get('first_air_date.gte') or params.get('air_date.gte') or params.get('release_date.gte') or '') > '2026-12-31'
                count = 500 if 'sparse' in str(params.get('query', '')) else 8
                secondary = 'release_date.gte' in params or 'air_date.gte' in params
                rows = [title(1000 + (10000 if secondary else 0) + (page - 1) * 20 + i, kind, search=True, future=future) for i in range(20)]
                if 'sparse' in str(params.get('query', '')):
                    for row in rows:
                        row['popularity'] = 1
                return {'page': page, 'total_pages': count, 'results': rows}
            kind = path[0]
            identifier = int(path[1])
            if current_case == 'runtime_timeout':
                await asyncio.sleep(1.2)
            if len(path) > 2:
                if path[2] == 'watch':
                    return {'results': {'DE': {'flatrate': [{'provider_id': 8}]}}}
                return {'results': [{'iso_3166_1': 'DE', 'release_dates': [{'type': 3, 'release_date': '2026-10-01T00:00:00Z'}]}]}
            result = title(identifier, kind, future=current_case == 'movie_upcoming')
            for name in params.get('append_to_response', '').split(','):
                if name == 'watch/providers':
                    result[name] = {'results': {'DE': {'flatrate': [{'provider_id': 8}]}}}
                elif name == 'release_dates':
                    result[name] = {'results': [{'iso_3166_1': 'DE', 'release_dates': [{'type': 3, 'release_date': '2026-10-01T00:00:00Z'}]}]}
                elif name:
                    result[name] = {}
            return result

        def reset():
            tmdb._cache._store.clear()
            chronological_discovery._cache._store.clear()
            if hasattr(chronological_discovery, '_snapshots'):
                for saved in chronological_discovery._snapshots.directory().glob('*.json'):
                    saved.unlink()
            contributor_search._candidate_cache._store.clear()
            contributor_evidence._summary_cache._store.clear()
            from core import catalog_search
            if hasattr(catalog_search, '_runtime_retry'):
                catalog_search._runtime_retry._store.clear()

        async def measure(label, mode, state, operation):
            counters.clear()
            start = time.perf_counter()
            result = await operation()
            row = {'case': label, 'mode': mode, 'state': state,
                   'ms': round((time.perf_counter() - start) * 1000, 2), **dict(counters)}
            if label == 'series_resolve':
                row.update(series_stages)
            if label.endswith('_sections_stream'):
                # Foreground readiness is not eliminated work. Drain the public
                # continuation before the next sample resets caches/counters.
                await asyncio.gather(*(entry[0] for entry in list(chronological_discovery._pending.values())))
                row['complete_ms'] = round((time.perf_counter() - start) * 1000, 2)
                row['complete_provider_requests'] = counters.get('provider_requests', 0)
            payload = result
            if label in ('game_list_rows','screen_list_rows'):
                result = {'results': result}
            if isinstance(result, dict):
                items = result.get('results', result.get('items', result.get('entries', [])))
                if label in browse_previews:
                    if bool(items) != (mode != 'show_all') or counters['provider_requests'] or counters['db_writes'] or result.get('cursor'):
                        raise AssertionError(f'{label} requires curated local hits only, without providers, writes or cursors')
                if label in preview_cases:
                    items = result
                    if not any(result.values()) or counters['provider_requests'] or counters['db_writes']:
                        raise AssertionError(f'{label} must return a local hit without providers or writes')
                if label == 'series_resolve':
                    items = [{'season': season['season_number'], **{key: episode[key] for key in
                        ('episode_number', 'title', 'air_date', 'runtime', 'watched', 'released')}}
                        for season in result['seasons'] for episode in season['episodes']]
                if label.startswith('game_contributor') or label in ('game_person_cached','game_company_cached',
                        'screen_actor_works','screen_crew_works','screen_studio_works'):
                    items=result['works']
                if label=='game_credits':items=result['people']+result['game_characters']
                if label=='game_person_roles':items=result['roles']
                if label=='game_portraits':items=result['people']
                if label.startswith('game_statistics'):items=result.get('data') if isinstance(result.get('data'),list) else [result.get('data')]
                if result.get('sections'):
                    items = [item for section in result['sections'] for item in section['results']]
                elif isinstance(items, dict):
                    items = [item for section in items.values() for item in section]
                row['rows'] = len(items)
                # Fixture insertion timestamps are intentionally fresh each run;
                # compare game membership/order/progress without those clocks.
                if label in ('game_list_index','screen_list_index'):
                    identities = [item[:5] + item[6:] for item in items]
                    row['complete'] = result['complete']
                else:
                    identities = [{key: value for key, value in item.items() if key not in ('updated_at', 'year', 'genres')} for item in items] if label.startswith(('game_list', 'game_favorites','screen_list')) else items
                row['result_identity'] = hashlib.sha256(json.dumps(identities, sort_keys=True).encode()).hexdigest()
                if label in ('game_browse_pages','game_browse_timeline'):
                    # Retain the full fingerprint above. This additional hash
                    # proves adding precision metadata leaves all older fields,
                    # membership and ordering unchanged across this projection.
                    prior=[{key:value for key,value in item.items() if key not in (
                        'release_date_precision','release_quarter')} for item in items]
                    row['release_compatible_identity']=hashlib.sha256(json.dumps(prior,sort_keys=True).encode()).hexdigest()
                row['payload_bytes'] = len(json.dumps(payload).encode())
                row['total'] = result.get('total')
                row['has_more'] = result.get('has_more')
                row['pending'] = result.get('verification_pending')
                if label in ('game_company_availability','game_person_availability','person_tab_availability'):
                    row['result_identity']=hashlib.sha256(json.dumps(result.get('roles') or result['domains'],sort_keys=True).encode()).hexdigest()
                    row['pending']=result['pending']
                if label=='game_time_to_beat':
                    row['result_identity']=hashlib.sha256(json.dumps(result['estimates'],sort_keys=True).encode()).hexdigest()
                    row['pending']=result['status']['pending']
                if label=='game_offers':
                    row['result_identity']=hashlib.sha256(json.dumps({key:result[key] for key in ('country','country_source','steam_app_id')},sort_keys=True).encode()).hexdigest()
                    row['rows']=len(result['offers']);row['pending']=result['status']['pending']
                if label=='game_ratings':
                    row['result_identity']=hashlib.sha256(json.dumps(result['ratings'],sort_keys=True).encode()).hexdigest()
                    row['rows']=len(result['ratings'])-1;row['pending']=result['status']['pending']
                if label=='game_info':
                    row['result_identity']=hashlib.sha256(json.dumps(result['info'],sort_keys=True).encode()).hexdigest()
                    row['rows']=len(result['info']['age_ratings']);row['pending']=result['status']['pending']
                if label=='game_metadata':
                    row['result_identity']=hashlib.sha256(json.dumps({key:result[key] for key in ('primary_ready','entity_id','complete')},sort_keys=True).encode()).hexdigest()
                    row['rows']=int(result['primary_ready']);row['pending']=result['pending']
                if label=='game_details_cold':
                    row['primary_ready']=result['game_metadata_status']['primary_ready']
                    row['result_identity']=hashlib.sha256(json.dumps({key:result[key] for key in ('id','type','title')},sort_keys=True).encode()).hexdigest()
            samples.append(row)
            return result

        async def request(path, params):
            if current_case == 'sparse_viewport':
                counters['app_requests'] += 1
            if args.active_search_demand and path == 'quick-search/contributors':
                params = {**params, 'search_id': 'benchmark-search-window', 'search_generation': search_generation}
            if path=='games/people/images':
                response=await fixture.client.post('/tracking/'+path,json={'ids':portrait_ids})
            elif path == 'browse/context':
                response = await fixture.client.post('/tracking/browse/context', json={'items': [
                    {'type': 'movie', 'tmdb_id': identifier} for identifier in range(1000, 1024)
                ]})
            else:
                response = await fixture.client.get('/tracking/' + path, params=params)
            if response.status_code != 200:
                raise RuntimeError(f'{current_case}: {response.status_code}: {response.text[:200]}')
            if current_case == 'sparse_viewport':
                counters['app_response_bytes'] += len(response.content)
            if params.get('stream'):
                updates = [json.loads(line) for line in response.text.splitlines() if line]
                if any('error' in update for update in updates) or {update['index'] for update in updates} != set(range(4)):
                    raise RuntimeError('Incomplete category stream')
                return {'sections': [update['section'] for update in sorted(updates, key=lambda update: update['index'])],
                        'notice': next((update['notice'] for update in updates if update.get('notice')), None)}
            return response.json()

        async def game_candidates(query):
            if current_case=='game_search_prefix':
                from core.catalogue_providers import CatalogueProviders
                async def prefix_source(endpoint,statement):
                    counters['provider_requests']+=1;counters['provider:igdb/search']+=1
                    await asyncio.sleep(args.provider_delay_ms/1000)
                    return [] if 'search "Elden R";' in statement else [
                        {'id':119133,'name':'Elden Ring','game_type':{'id':0}},
                        {'id':9,'name':'Elden Sword','game_type':{'id':0}}]
                api=CatalogueProviders();api.validate=lambda *args:None;api.igdb=prefix_source
                return await api.search('igdb','game',query,1,50)
            counters['provider_requests'] += 1
            counters['provider:igdb/search'] += 1
            await asyncio.sleep(args.provider_delay_ms / 1000)
            return [{'external_id':str(8000000+i),'name':f'Benchmark game {i:05}','game_class':'game'} for i in range(50)]

        from core import game_browse
        from core.game_browse_sources import GameBrowseSources
        def game_relevance_fixture(index):
            if current_case in {'game_browse_pages', 'game_browse_newest', 'game_browse_genre_platform'}:
                # Exercise rating-only, follow-only, and ineligible evidence
                # without starving the existing two-page workload.
                return {'rating_count': 5 if index % 3 == 0 else 0, 'hypes': 2 if index % 3 == 1 else 0}
            return {'rating_count': 5}
        game_sources = GameBrowseSources(fixture.Session)
        game_sources.api.validate = lambda *args: None
        async def game_provider(endpoint, query):
            counters['provider_requests'] += 1
            counters['provider:igdb/'+endpoint] += 1
            if endpoint == 'companies':
                await asyncio.sleep(args.provider_delay_ms / 1000)
                return [{'id':7000000,'name':'Portfolio company'}] if 'Portfolio company' in query else []
            if endpoint!='external_games':await asyncio.sleep(args.provider_delay_ms / 1000)
            if endpoint=='genres':return [{'id':5,'name':'Role-playing (RPG)'},{'id':9,'name':'Adventure'}]
            if endpoint=='platforms':return [{'id':6,'name':'PC (Microsoft Windows)'},{'id':167,'name':'PlayStation 5','platform_family':{'name':'PlayStation'}}]
            if endpoint=='external_game_sources':return [{'id':1,'name':'IGDB'},{'id':2,'name':'Steam'}]
            if endpoint=='popularity_types':return [{'id':1,'name':'Visits','external_popularity_source':1}]
            if endpoint=='popularity_primitives':
                offset=int(re.search(r'offset (\d+)',query).group(1))
                return [{'game_id':8000000+i,'value':1000-i,'calculated_at':int(time.time())} for i in range(offset,min(offset+100,300))]
            if endpoint=='release_dates':
                offset=int(re.search(r'offset (\d+)',query).group(1));rows=[]
                for index in range(offset,min(offset+100,300)):
                    stamp=1704067200+(299-index)*86400
                    point={'date':stamp,'date_format':{'format':'YYYYMMDD'},'status':{'name':'Full Release'}}
                    early={'date':1519257600,'date_format':{'format':'YYYYMMDD'},'status':{'name':'Early Access'}}
                    game={'id':8000000+index,'name':f'Benchmark release {index}','game_type':{'id':0},
                        **game_relevance_fixture(index),
                        'first_release_date':early['date'] if index%3==0 else stamp,
                        'release_dates':[early,point] if index%3==0 else [point]}
                    rows.append({'id':index+1,'game':game,**point})
                return rows
            if endpoint=='external_games':
                appids=[int(value) for value in re.search(r'uid=\(([^)]+)\)',query).group(1).replace('"','').split(',')]
                counters['steam_candidates']+=len(appids)
                games=await game_provider('games','fields id; where id=('+','.join(str(8000000+appid-1) for appid in appids)+');')
                # Count this as one real external_games request, not a second
                # synthetic games request used only to reuse fixture construction.
                counters['provider_requests']-=1;counters['provider:igdb/games']-=1
                return [{'uid':str(appid),'game':game} for appid,game in zip(appids,games)]
            if endpoint=='games':
                searching=query.startswith('search ')
                if not searching and 'id=(' not in query:
                    offset=int(re.search(r'offset (\d+)',query).group(1));rows=[]
                    for index in range(300):
                        stamp=1704067200+(299-index)*86400
                        point={'date':stamp,'date_format':{'format':'YYYYMMDD'},'status':{'name':'Full Release'}}
                        early={'date':1519257600,'date_format':{'format':'YYYYMMDD'},'status':{'name':'Early Access'}}
                        rows.append({'id':8000000+index,'name':f'Benchmark release {index}','game_type':{'id':0},
                            **game_relevance_fixture(index),
                            'first_release_date':early['date'] if index%3==0 else stamp,
                            'release_dates':[early,point] if index%3==0 else [point]})
                    return sorted(rows,key=lambda row:row['first_release_date'],reverse=True)[offset:offset+100]
                if query.startswith('search "Elden R";'):return []
                broader=query.startswith('search "Elden";')
                if searching:
                    offset=int(re.search(r'offset (\d+)',query).group(1));ids=range(8000000+offset,8000000+min(offset+100,160 if broader else 300))
                else:ids=map(int,re.search(r'id=\(([\d,]+)\)',query).group(1).split(','))
                return [{'id':identifier,'slug':f'benchmark-game-{identifier-8000000}',
                    **game_relevance_fixture(identifier-8000000),
                    'name':(f'Elden Ring benchmark {identifier-8000000:05}' if identifier%2==0 else f'Unrelated benchmark {identifier-8000000:05}') if broader else f'Benchmark game {identifier-8000000:05}',
                    'game_type':{'id':0},'first_release_date':1704067200+((identifier%20)*86400 if searching else 0),
                    'release_dates':[{'date':1704067200+((identifier%20)*86400 if searching else 0),
                        'date_format':{'id':0,'format':'YYYYMMDD'}}],
                    'genres':[{'id':5 if identifier%2==0 else 9,'name':'Role-playing (RPG)' if identifier%2==0 else 'Adventure'}],
                    'platforms':[{'id':6,'name':'PC (Microsoft Windows)'}] if identifier%3 else [{'id':167,'name':'PlayStation 5','platform_family':{'name':'PlayStation'}}]}
                    for identifier in ids]
            raise RuntimeError('Unexpected Games benchmark provider endpoint')
        game_sources.igdb=game_provider
        critic_clock={}
        async def critic_provider(provider,url,**kwargs):
            if provider=='steam':
                counters['provider_requests']+=1;counters['provider:steam/chart']+=1
                await asyncio.sleep(args.provider_delay_ms/1000)
                return {'response':{'last_update':int(time.time()),'ranks':[{'rank':i,'appid':i,'concurrent_in_game':1000-i} for i in range(1,101)]}}
            counters['provider_requests']+=1;counters['provider:'+provider+'/critic']+=1
            await asyncio.sleep(args.provider_delay_ms/1000)
            if provider=='wikidata':
                indices=sorted({int(value) for value in re.findall(r'benchmark-game-(\d+)',kwargs['params']['query'])})
                return {'results':{'bindings':[{
                    name:{'value':value} for name,value in {'key':f'rawg-benchmark-{i}',
                        'item':f'http://www.wikidata.org/entity/Q{4000000+i}',
                        'slug':f'benchmark-game-{i}','id':str(8000000+i)}.items()
                } for i in indices if i%7]}}
            if provider=='rawg':
                index=int(url.rsplit('-',1)[1])
                return {'id':10000+index,'slug':f'rawg-benchmark-{index}',
                    'released':'2024-01-01','metacritic':90 if index%3==0 else 70}
            raise RuntimeError('Unexpected critic benchmark provider')
        game_sources.request=critic_provider
        publish_progress=game_sources.cache.publish
        async def record_critic_progress(provider,kind,key,token,data,max_stale):
            await publish_progress(provider,kind,key,token,data,max_stale)
            if current_case=='game_browse_critic' and data.get('rows') and 'first_verified_ms' not in counters:
                counters['first_verified_ms']=round((time.perf_counter()-critic_clock['start'])*1000,2)
        game_sources.cache.publish=record_critic_progress
        if args.case and 'game_portraits' in args.case:
            from core.game_imdb_source import IMDbGameSource
            async def portrait_provider(self,natives):
                counters['provider_requests']+=1;counters['provider:imdb/portraits']+=1
                await asyncio.sleep(args.provider_delay_ms/1000)
                return {native:{'image':'https://m.media-amazon.com/images/M/fixture._V1_.jpg',
                    'width':185,'height':278} for native in natives}
            IMDbGameSource.portraits=portrait_provider
        event.listen(fixture.engine.sync_engine, 'before_cursor_execute', sql_start)
        event.listen(fixture.engine.sync_engine, 'after_cursor_execute', sql_end)
        feed = [{**title(1000 + i), 'imdb_votes': 10000, 'imdb_id': f'tt{1000+i}', 'imdb_score': 8} for i in range(120)]
        cases = [
            ('game_credits',f'games/works/{game_credits_id}/credits',{})] if not args.case or 'game_credits' in args.case else []
        if args.case and 'game_portraits' in args.case:cases += [('game_portraits','games/people/images',{})]
        if args.case and 'game_title_mapping' in args.case:
            cases += [('game_title_mapping','benchmark/game-title-mapping',{})]
        if args.case and 'game_title_mapping_deep' in args.case:
            cases += [('game_title_mapping_deep','benchmark/game-title-mapping-deep',{})]
        if game_contributor_id:
            path=f'contributors/actor/catalogue:{game_contributor_id}'
            cases += [('game_contributor',path,{'media_type':'game'}),
                ('game_contributor_listed',path,{'media_type':'game','list_scope':'in','status':'completed'}),
                ('game_contributor_pages',path,{'media_type':'game'})]
            cases += [('game_people_search','quick-search/contributors',{'q':'Game works performer','kind':'actor','work_domain':'game'}),
                ('game_people_shared','quick-search/contributors',{'q':'Game works performer','kind':'actor'})]
            cases += [('game_person_cached',path,{'media_type':'game'}),('game_person_status','games/people/nm8000000/imdb',{})]
            if args.case and 'game_person_roles' in args.case:
                cases += [('game_person_roles','games/people/nm8000000/imdb',{'work_id':role_work_ids})]
            if args.case and 'game_person_name_search' in args.case:
                cases += [('game_person_name_search','quick-search/contributors',{'q':'Game works performer','kind':'people','work_domain':'game'})]
            if args.case and 'game_person_availability' in args.case:
                cases += [('game_person_availability',path+'/availability',{})]
            if args.case and 'person_tab_availability' in args.case:
                cases += [('person_tab_availability',path.replace('/actor/','/person/')+'/availability',{})]
            if args.case and 'game_person_review' in args.case:
                cases += [('game_person_review','games/people/nm8000000/imdb/titles',{})]
        if screen_person_id:
            cases += [('screen_actor_works',f'contributors/actor/catalogue:{screen_person_id}',{}),
                      ('screen_crew_works',f'contributors/staff/catalogue:{screen_person_id}',{})]
        if screen_studio_id:
            cases.append(('screen_studio_works', f'contributors/studio/catalogue:{screen_studio_id}', {}))
        cases += [
            *([('game_company_cached',f'contributors/studio/catalogue:{game_company_id}',{'media_type':'game','include_tab_snapshot':'true'})] if game_company_id else []),
            *([('game_company_availability',f'contributors/studio/catalogue:{game_company_id}/availability',{})] if game_company_id else []),
            *([('game_company_search','quick-search/contributors',{'q':'Portfolio company','kind':'studio','work_domain':'game'})] if game_company_id else []),
            ('game_search', 'games/search', {'q': 'Benchmark'}),
            *([('game_time_to_beat',f'games/works/{first_game.id}/time-to-beat',{})] if args.case and 'game_time_to_beat' in args.case else []),
            *([('game_offers',f'games/works/{first_game.id}/offers',{'country':'DE'})] if args.case and 'game_offers' in args.case else []),
            *([('game_ratings',f'games/works/{first_game.id}/ratings',{})] if args.case and 'game_ratings' in args.case else []),
            *([('game_info',f'games/works/{first_game.id}/info',{'country':'DE'})] if args.case and 'game_info' in args.case else []),
            *([('game_metadata',f'games/works/{first_game.id}/metadata',{})] if args.case and 'game_metadata' in args.case else []),
            *([('game_details_cold',f'catalogue/entities/{first_game.id}/details',{})] if args.case and 'game_details_cold' in args.case else []),
            ('game_search_prefix','games/search',{'q':'Elden R'}),
            *([('game_children',f'games/works/{children_base}/children',{'limit':24})] if children_base else []),
            ('game_browse_preview','games/browse',{'limit':6}),
            *([(name,'games/browse',{'limit':limit,'category':'most_played'})
                for name,limit in [('game_browse_most_played_preview',6),('game_browse_most_played_grid',24)]]
                if args.case and any(name.startswith('game_browse_most_played') for name in args.case) else []),
            ('game_browse_grid','games/browse',{'limit':24}),
            ('game_browse_pages','games/browse',{'limit':24}),
            *([('game_browse_newest','games/browse',{'limit':24,'category':'newest'})]
                if args.case and 'game_browse_newest' in args.case else []),
            ('game_browse_timeline','games/browse',{'limit':24,'category':'newest','timeline':'true','q':'Benchmark'}),
            ('game_browse_partial_search','games/browse',{'limit':24,'q':'Elden R'}),
            ('game_browse_genre_platform','games/browse',{'limit':24,'genres':'igdb.genre:5','platforms':'pc'}),
            *([('game_browse_critic','games/browse',{'limit':24,'min_metacritic':80})]
                if args.case and 'game_browse_critic' in args.case else []),
            ('game_list', f'games/users/{viewer.username}/list', {'limit': 50}),
            ('game_list_complete', f'games/users/{viewer.username}/list', {'complete': 'true'}),
            *([(f'screen_list_complete{suffix}',f'profile/{viewer.username}/{scope}',{})
                for suffix,scope in (('','all'),('_movie','movie'),('_series','series'))
                if args.case and f'screen_list_complete{suffix}' in args.case]),
            *([(f'screen_list_window{suffix}',f'profile/{viewer.username}/{scope}/list',{'limit':100})
                for suffix,scope in (('','all'),('_movie','movie'),('_series','series'))
                if args.case and f'screen_list_window{suffix}' in args.case]),
            *([('screen_list_index',f'profile/{viewer.username}/all/index',{})] if args.case and 'screen_list_index' in args.case else []),
            *([('screen_list_rows',f'profile/{viewer.username}/all/rows',{'ids':screen_ids[:100]})]
                if args.case and 'screen_list_rows' in args.case else []),
            *([('game_list_index', f'games/users/{viewer.username}/index', {})] if args.case and 'game_list_index' in args.case else []),
            *([('game_list_rows', f'games/users/{viewer.username}/rows', {'ids':role_work_ids})] if args.case and 'game_list_rows' in args.case else []),
            *([('game_list_window', f'games/users/{viewer.username}/list', {'grouped':'true','limit':100})] if args.case and 'game_list_window' in args.case else []),
            *([('game_statistics_overview',f'games/users/{viewer.username}/statistics',{}),
                ('game_statistics_rebuild',f'games/users/{viewer.username}/statistics',{}),
                ('game_statistics_actors',f'games/users/{viewer.username}/statistics',{'section':'actors','sort':'time'}),
                ('game_statistics_actors_page_two',f'games/users/{viewer.username}/statistics',{'section':'actors','sort':'time','page':2})] if game_statistics_enabled else []),
            ('game_list_page_two', f'games/users/{viewer.username}/list', {'limit': 50, 'offset': 50}),
            ('game_list_genre_year', f'games/users/{viewer.username}/list', {'genre': 'Role-playing (RPG)', 'year': '2024', 'limit': 2}),
            ('game_list_status', f'games/users/{viewer.username}/list', {'status': 'playing', 'sort': 'score', 'limit': 50}),
            ('game_favorites', f'games/users/{viewer.username}/favorites', {'limit': 50}),
            ('game_favorites_page_two', f'games/users/{viewer.username}/favorites', {'limit': 50, 'offset': 50}),
            ('game_activity_profile', f'games/users/{viewer.username}/activity', {'limit': 12}),
            *([('screen_activity_profile',f'people/{viewer.username}',{})]
                if args.case and 'screen_activity_profile' in args.case else []),
            *([('profile_social',f'people/{viewer.username}/social',{})]
                if args.case and 'profile_social' in args.case else []),
            ('movie_exact', 'catalog', {'q': 'Benchmark title', 'media_type': 'movie'}),
            ('movie_typo', 'catalog', {'q': 'benchnark titl', 'media_type': 'movie'}),
            ('series_exact', 'catalog', {'q': 'Benchmark title', 'media_type': 'series'}),
            ('combined_titles', None, {}),
            ('movie_genre_score', 'browse', {'q': 'Benchmark title', 'genres': '18', 'min_score': 7}),
            ('movie_streaming', 'browse', {'q': 'Benchmark title', 'provider': 8}),
            ('movie_cinema', 'browse', {'q': 'Benchmark title', 'cinema': 'true'}),
            ('movie_newest', 'browse', {'sort': 'newest'}),
            ('series_upcoming', 'browse', {'media_type': 'series', 'sort': 'upcoming'}),
            ('timeline_text', 'browse', {'media_type': 'series', 'q': 'Benchmark', 'timeline': 'true'}),
            ('default_sections', 'browse/sections', {}),
            ('series_sections', 'browse/sections', {'media_type': 'series'}),
            *([] if args.baseline_ref else [
                ('series_sections_stream', 'browse/sections', {'media_type': 'series', 'stream': 'true'}),
                ('movie_sections_stream', 'browse/sections', {'media_type': 'movie', 'stream': 'true'}),
            ]),
            ('actor', 'quick-search/contributors', {'q': 'Benchmark', 'kind': 'actor'}),
            ('crew', 'quick-search/contributors', {'q': 'Benchmark', 'kind': 'staff'}),
            ('studio', 'quick-search/contributors', {'q': 'Benchmark', 'kind': 'studio'}),
            ('sparse_viewport', None, {}),
            ('details_then_timeline', None, {}),
            *([('series_resolve', None, {})] if args.case and 'series_resolve' in args.case else []),
            ('negative_studio', 'quick-search/contributors', {'q': 'Negative', 'kind': 'studio'}),
            ('empty_query', 'catalog', {'q': 'zz-no-match', 'media_type': 'movie'}),
            ('runtime_timeout', 'catalog', {'q': 'Benchmark title', 'media_type': 'movie'}),
            ('provider_failure', 'catalog', {'q': 'zz-no-match', 'media_type': 'movie'}),
            ('page_two', 'browse', {'q': 'Benchmark title', 'page': 2, 'source': 'remote'}),
            ('people_combined', 'quick-search/contributors', {'q': 'Benchmark', 'kind': 'people',
                **({'group_people': 'true'} if 'group_people' in inspect.signature(contributor_search.search_contributors).parameters else {})}),
            ('all_contributors', 'quick-search/contributors', {'q': 'Benchmark', 'kind': 'all'}),
            ('date_genre_score', 'browse', {'q': 'Benchmark title', 'genres': '18', 'min_score': 7, 'start': '2026-01-01', 'end': '2026-12-31'}),
            ('series_airing', 'browse', {'q': 'Benchmark title', 'media_type': 'series', 'status': 'airing'}),
            ('series_returning', 'browse', {'q': 'Benchmark title', 'media_type': 'series', 'status': 'returning'}),
            ('series_finished', 'browse', {'q': 'Benchmark title', 'media_type': 'series', 'status': 'finished'}),
            ('series_cancelled', 'browse', {'q': 'Benchmark title', 'media_type': 'series', 'status': 'cancelled'}),
            ('movie_released', 'browse', {'q': 'Benchmark title', 'status': 'released'}),
            ('movie_upcoming', 'browse', {'sort': 'upcoming'}),
            ('movie_oldest', 'browse', {'sort': 'oldest'}),
            ('movie_alphabetical', 'browse', {'sort': 'title'}),
            ('grid_popular', 'browse', {'sort': 'popular'}),
            ('grid_trending', 'browse', {'sort': 'trending'}),
            ('grid_score', 'browse', {'sort': 'score', 'min_score': 7}),
            ('cinema_rereleases', 'browse', {'sort': 'newest', 'cinema': 'true', 'include_rereleases': 'true'}),
            ('filter_options', 'browse/facets', {'genres': '18'}),
            ('viewer_context', 'browse/context', {}),
            ('auto_combined_empty', None, {}),
            ('auto_combined_established', None, {}),
            ('auto_separate_empty', None, {}),
            ('auto_browse_empty', None, {}),
        ]
        if preview:
            cases.extend([
                ('quick_local_titles', 'quick-search/local', {'q':'Fixture movie', 'area':'titles'}),
                ('browse_local_movie', 'browse', {'q':'Fixture movie', 'preview':'true'}),
                ('browse_local_series', 'browse', {'q':'Fixture series', 'media_type':'series', 'preview':'true'}),
                ('game_browse_local', 'games/browse', {'q':'Benchmark game', 'preview':'true'}),
                ('quick_local_names', 'quick-search/local', {'q':'Fixture Actro', 'area':'contributors'}),
                ('quick_local_studio', 'quick-search/local', {'q':'Fixture Studio', 'area':'contributors'}),
            ])
        if args.edge_cases_only:
            cases = [case for case in cases if case[0] in ('actor', 'crew', 'studio', 'negative_studio', 'empty_query', 'runtime_timeout', 'provider_failure', 'page_two', 'people_combined', 'all_contributors')]
        elif args.filters_only:
            cases = [case for case in cases if case[0] in ('date_genre_score', 'series_airing', 'series_returning',
                'series_finished', 'series_cancelled', 'movie_released', 'movie_upcoming', 'movie_oldest',
                'movie_alphabetical', 'grid_popular', 'grid_trending', 'grid_score', 'cinema_rereleases', 'filter_options')]
        elif args.stress_only:
            cases = [case for case in cases if case[0] in ('movie_exact', 'combined_titles', 'actor', 'crew', 'studio', 'default_sections')]
        elif args.contributors_only:
            cases = [case for case in cases if case[1] == 'quick-search/contributors']
        if args.case:
            selected = set(args.case)
            if selected - {case[0] for case in cases}:
                raise ValueError('Unknown case for the selected matrix')
            cases = [case for case in cases if case[0] in selected]
        with ExitStack() as stack:
            if args.stage_timings:
                from core import studio_discovery

                def timed_stage(name, function):
                    @wraps(function)
                    async def timed(*values, **options):
                        started = time.perf_counter()
                        try:
                            result = await function(*values, **options)
                            if name in ('people_evidence', 'studio_evidence'):
                                counters['evidence_credit_rows'] += sum(len(payload.get(field) or [])
                                    for payload in result[0].values() for field in ('cast', 'crew', 'works'))
                            return result
                        finally:
                            counters[f'stage:{name}:ms'] += (time.perf_counter() - started) * 1000
                            counters[f'stage:{name}:calls'] += 1
                    return timed

                for module, attribute, name in (
                    (contributor_search, 'local_matches', 'local_candidates'),
                    (contributor_search, '_discover_candidates', 'candidate_discovery'),
                    (contributor_search, 'verified_people', 'people_verification'),
                    (contributor_search, 'verified_studios', 'studio_verification'),
                    *([(contributor_search, 'verification_policy', 'viewer_policy')]
                      if hasattr(contributor_search, 'verification_policy') else []),
                    (contributor_search, 'cached_evidence', 'people_evidence'),
                    (studio_discovery, 'cached_evidence', 'studio_evidence'),
                    (contributor_search, 'local_evidence', 'people_local_eligibility'),
                    (studio_discovery, 'local_evidence', 'studio_local_eligibility'),
                    (contributor_evidence, 'load_evidence', 'worker_provider_evidence'),
                    (contributor_search, 'discover_people', 'game_people_discovery'),
                    (contributor_search, 'discover_companies', 'game_company_discovery'),
                    (contributor_search, 'game_matches', 'game_candidates'),
                ):
                    stack.enter_context(patch.object(module, attribute,
                        timed_stage(name, getattr(module, attribute))))

                def timed_sync_stage(name, function):
                    @wraps(function)
                    def timed(*values, **options):
                        started = time.perf_counter()
                        try:
                            return function(*values, **options)
                        finally:
                            counters[f'stage:{name}:ms'] += (time.perf_counter() - started) * 1000
                            counters[f'stage:{name}:calls'] += 1
                    return timed
                for module, attribute, name in (
                    (contributor_evidence, '_work_summary', 'policy_summary'),
                    (contributor_search, 'ranked_results', 'ranking'),
                ):
                    stack.enter_context(patch.object(module, attribute,
                        timed_sync_stage(name, getattr(module, attribute))))
            if args.case and 'game_details_cold' in args.case:
                from core import game_metadata
                from core.catalogue_normalize import normalize_igdb,GAME_ARTWORK_VERSION
                async def cold_primary(provider,kind,native,*,on_primary=None):
                    counters['provider_requests']+=1;counters['provider:igdb/primary']+=1
                    await asyncio.sleep(args.provider_delay_ms/1000)
                    raw={'id':int(native),'name':'Benchmark game 00000','summary':'Primary synopsis',
                        'game_type':{'id':0,'type':'Main Game'},'_coverage':{'primary_complete':True,
                            'characters_complete':False,'release_precision_version':RELEASE_VERSION,'artwork_policy_version':GAME_ARTWORK_VERSION}}
                    if on_primary:await on_primary(normalize_igdb(raw),{'game':raw})
                    counters['provider_requests']+=1;counters['provider:igdb/characters']+=1
                    await asyncio.sleep(args.provider_delay_ms/1000)
                    raw['_coverage']['characters_complete']=True
                    return normalize_igdb(raw),{'game':raw}
                stack.enter_context(patch.object(game_metadata,'CatalogueProviders',return_value=SimpleNamespace(validate=lambda *args:None,detail=cold_primary)))
                if args.primary_blocking_reference:
                    original_ensure=game_metadata.GameMetadata.ensure
                    async def blocking_primary(self,db,work,**kwargs):
                        return await original_ensure(self,db,work,**{**kwargs,'wait_seconds':15})
                    stack.enter_context(patch.object(game_metadata.GameMetadata,'ensure',blocking_primary))
            from core import game_company_discovery
            company_discovery = game_company_discovery.GameCompanyDiscovery(fixture.Session, sources=game_sources)
            stack.enter_context(patch.object(game_company_discovery, 'GameCompanyDiscovery', return_value=company_discovery))
            from core import game_people_discovery
            async def people_candidates(term):
                counters['provider_requests'] += 1
                counters['provider:imdb/names'] += 1
                await asyncio.sleep(args.provider_delay_ms / 1000)
                return [{'id':'nm8000000','name':'Game works performer','image':None}] if current_case=='game_person_name_search' else []
            people_source = SimpleNamespace(people_candidates=people_candidates)
            people_discovery = game_people_discovery.GamePeopleDiscovery(fixture.Session, sources=game_sources, source=people_source)
            stack.enter_context(patch.object(game_people_discovery, 'GamePeopleDiscovery', return_value=people_discovery))
            if args.case and 'game_offers' in args.case:
                stack.enter_context(patch.object(provider_settings,'itad_api_key','fixture-itad-key'))
            async def measured_provider(*values, **options):
                result = await provider(*values, **options)
                counters['provider_payload_bytes'] += len(json.dumps(result).encode())
                return result
            stack.enter_context(patch.object(tmdb, '_request', side_effect=measured_provider))
            from core import browse as browse_core
            if hasattr(chronological_discovery, '_snapshots'):
                from core.release_snapshots import ReleaseSnapshots
                snapshot_directory = stack.enter_context(TemporaryDirectory())
                stack.enter_context(patch.object(chronological_discovery, '_snapshots', ReleaseSnapshots(lambda: Path(snapshot_directory))))
            original_sections = getattr(browse_core, 'iter_browse_sections', None)
            async def timed_sections(*values, **options):
                started = time.perf_counter()
                async for update in original_sections(*values, **options):
                    counters[f'shelf:{update["index"]}:ready_ms'] = round((time.perf_counter() - started) * 1000, 2)
                    yield update
            if original_sections:
                stack.enter_context(patch.object(browse_core, 'iter_browse_sections', side_effect=timed_sections))
            stack.enter_context(patch('core.game_discovery.candidates', side_effect=game_candidates))
            stack.enter_context(patch.object(game_browse,'GameBrowseSources',return_value=game_sources))
            if args.critic_blocking_reference:
                original_page=game_browse.GameBrowse.page
                async def blocking_page(self,query,**kwargs):
                    return await original_page(self,query,**{**kwargs,'wait_seconds':None})
                stack.enter_context(patch.object(game_browse.GameBrowse,'page',blocking_page))
            stack.enter_context(patch('core.mdblist_discovery.ranked_rows', AsyncMock(return_value=(feed, False))))
            if args.skip_contributor_relevance:
                async def unverified_studios(db, viewer, rows, api_key, **options):
                    return rows, False
                stack.enter_context(patch.object(contributor_search, 'verified_studios', side_effect=unverified_studios))
                stack.enter_context(patch.object(contributor_search, 'verified_people', AsyncMock(return_value=False)))
            for mode in ('curated', 'floor_disabled', 'show_all'):
                exclusions = [] if mode == 'show_all' else [99]
                async with fixture.Session() as db:
                    for reader in search_viewers:
                        saved = await db.scalar(select(UserSettings).where(UserSettings.user_id == reader.id))
                        saved.preferences = ({'game_min_ratings': 0, 'game_min_follows': 0, 'game_upcoming_min_follows': 0}
                            if mode == 'floor_disabled' else {})
                        profile = await db.scalar(select(UserProfileData).where(UserProfileData.user_id == reader.id))
                        profile.minimum_movie_runtime = 0 if mode == 'show_all' else 30
                        profile.excluded_categories = exclusions
                    await db.commit()
                installed_exclusions = exclusions
                for label, path, values in cases:
                    desired_exclusions = ([99,10767] if exclusions and label in ('screen_actor_works','screen_crew_works')
                                          else exclusions)
                    if desired_exclusions != installed_exclusions:
                        async with fixture.Session() as db:
                            for reader in search_viewers:
                                profile = await db.scalar(select(UserProfileData).where(UserProfileData.user_id == reader.id))
                                profile.excluded_categories = desired_exclusions
                            await db.commit()
                        installed_exclusions = desired_exclusions
                    current_case = label
                    search_generation += 1
                    if studio_fixture:
                        values = {**values, 'q': args.studio_query}
                    reset()
                    if label=='game_portraits':
                        async with fixture.Session() as db:
                            await db.execute(delete(MetadataSnapshot).where(MetadataSnapshot.kind=='game_person_image'))
                            await db.commit()
                    if label in ('game_title_mapping','game_title_mapping_deep'):
                        async with fixture.Session() as db:
                            await db.execute(delete(MetadataSnapshot).where(MetadataSnapshot.kind.in_(
                                ('game_title_candidates','game_match_store','game_match_credits','game_match_news')
                                if label=='game_title_mapping_deep' else ('game_title_candidates',))))
                            await db.commit()
                    if label=='game_details_cold':
                        async with fixture.Session() as db:
                            await db.execute(delete(MetadataSnapshot).where(MetadataSnapshot.provider=='igdb',
                                MetadataSnapshot.kind=='game',MetadataSnapshot.external_id=='9000000'))
                            await db.commit()
                    if label == 'series_resolve':
                        async with fixture.Session() as db:
                            show_ids = select(Show.id).where(Show.tmdb_id == 9900001)
                            await db.execute(delete(Media).where(or_(Media.tmdb_id == 9900001,
                                Media.show_id.in_(show_ids))))
                            await db.execute(delete(Show).where(Show.tmdb_id == 9900001))
                            await db.commit()
                    if path == 'quick-search/contributors':
                        async with fixture.Session() as db:
                            await db.execute(delete(MetadataSnapshot).where(MetadataSnapshot.kind.in_(('game_company_search','game_people_search'))))
                            await db.commit()
                    if label.startswith('game_browse'):
                        async with fixture.Session() as db:
                            await db.execute(delete(MetadataSnapshot).where(or_(MetadataSnapshot.kind.like('game_browse%'),MetadataSnapshot.kind=='game_timeline_windows')))
                            await db.commit()
                        if label=='game_browse_critic':
                            async with fixture.Session() as db:
                                await db.execute(delete(MetadataSnapshot).where(MetadataSnapshot.kind=='game_critic_bridge'))
                                await db.commit()
                    if path == 'quick-search/contributors':
                        async with fixture.Session() as db:
                            await db.execute(delete(ContributorEvidence))
                            await db.commit()
                    if label in ('game_person_availability','person_tab_availability'):
                        # Neighboring contributor-search cases clear their
                        # evidence. Restore this case's cached fixture before
                        # measurement, including when cases run together.
                        async with fixture.Session() as db:
                            await db.merge(ContributorEvidence(**availability_evidence))
                            await db.commit()
                    params = {'region': 'DE', **values}
                    if mode == 'show_all' and path and (path.startswith('browse') or path=='games/browse'):
                        params['unfiltered'] = 'true'

                    async def operation(path=path, params=params, label=label, mode=mode):
                        if label == 'series_resolve':
                            stage_started = time.perf_counter()
                            response = await fixture.client.post('/tracking/catalog/series/9900001')
                            if response.status_code != 200:
                                raise RuntimeError(f'Series resolution failed: {response.status_code}')
                            identifier = response.json()['id']
                            primary = await request(f'title/{identifier}', {'episodes': 'false'})
                            if any(season.get('episodes') for season in primary['seasons']):
                                raise RuntimeError('Initial detail transferred hidden episode rows')
                            series_stages.update(primary_ready_ms=round((time.perf_counter()-stage_started)*1000, 2),
                                primary_provider_requests=counters['provider_requests'], primary_db_reads=counters['db_reads'],
                                primary_db_writes=counters['db_writes'], primary_payload_bytes=len(json.dumps(primary).encode()))
                            catalogue = await request(f'title/{identifier}/seasons', {})
                            if not catalogue['season_status']['ready'] or catalogue['season_status']['pending']:
                                raise RuntimeError('Successful series acquisition did not settle')
                            result = {**primary, 'seasons': catalogue['seasons'], 'episodes_loaded': True}
                            if len(result['seasons']) != 12 or any(len(season['episodes']) != 8 for season in result['seasons']):
                                raise RuntimeError('Series resolution lost seasons or episodes')
                            if result['overview'] != 'Complete synopsis':
                                raise RuntimeError('Series resolution lost primary metadata')
                            return result
                        if label=='game_portraits':
                            result=await request(path,params)
                            people=result['people']
                            if [person['id'] for person in people]!=portrait_ids or any(person['state']!='ready' for person in people):
                                raise RuntimeError('Portrait batch lost people or returned pending evidence')
                            expected=0 if args.baseline_ref else 4
                            if sum('image.tmdb.org' in (person['image'] or '') for person in people)!=expected:
                                raise RuntimeError('TMDB priority or IMDb fallback changed unexpectedly')
                            if any(not person['image'] for person in people):raise RuntimeError('Fallback lost an available portrait')
                            return result
                        if label == 'game_person_name_search':
                            result = await request(path, params)
                            if [row['key'] for row in result['results']['actor']] != [f'catalogue:{game_contributor_id}']:
                                raise RuntimeError('Name discovery lost its canonical verified game person')
                            if result.get('verification_pending') or not result.get('partial'):
                                raise RuntimeError('Cached unresolved person lost partial mapping evidence or became pending')
                            if 'SOURCE_EVIDENCE_SENTINEL' in json.dumps(result):
                                raise RuntimeError('Name discovery transferred full person source evidence')
                            for identity in counters:
                                sql=sql_patterns.get(identity.removeprefix('sql:'),'') if identity.startswith('sql:') else ''
                                if re.search(r'catalogue_metadata_snapshots_\d+\.payload(?:,|\s+AS|\s+FROM)',sql):
                                    raise RuntimeError('Name discovery hydrated a full career instead of compact job evidence')
                            return result
                        if label == 'game_company_search':
                            result = await request(path, params)
                            if [row['key'] for row in result['results']['studio']] != [f'catalogue:{game_company_id}']:
                                raise RuntimeError('Company discovery lost its verified canonical portfolio')
                            if result.get('verification_pending') or result.get('partial'):
                                raise RuntimeError('Fresh complete company unexpectedly pending or partial')
                            if 'COMPANY_RAW_SENTINEL' in json.dumps(result):
                                raise RuntimeError('Company search transferred full portfolio evidence')
                            return result
                        if label=='game_details_cold':
                            result=await request(path,params)
                            if result['id']!=first_game.id or result['type']!='game':
                                raise RuntimeError('Cold detail shell lost canonical identity')
                            return result
                        if label=='game_metadata':
                            result=await request(path,params)
                            if not result['primary_ready'] or not result['complete'] or result['pending'] or result['entity_id']!=first_game.id:
                                raise RuntimeError('Warm primary metadata lost canonical identity or requeued a fresh snapshot')
                            if counters['provider_requests'] or counters['db_writes']:raise RuntimeError('Warm metadata performed provider work or writes')
                            if 'SENTINEL' in json.dumps(result):raise RuntimeError('Metadata exposed raw source evidence')
                            for identity in counters:
                                sql=sql_patterns.get(identity.removeprefix('sql:'),'') if identity.startswith('sql:') else ''
                                if 'catalogue_metadata_snapshots.payload' in sql:raise RuntimeError('Metadata status hydrated raw provider evidence')
                            return result
                        if label=='game_info':
                            result=await request(path,params)
                            if result['info']['steam_app_id']!='9000000' or result['info']['requirements']['minimum'][0]['value']!='12 GB RAM':
                                raise RuntimeError('Cached game requirements lost identity or minimum tier')
                            if result['country']!='DE' or result['status']['pending'] or not result['status']['complete']:
                                raise RuntimeError('Cached game info lost country or queued fresh data')
                            if counters['provider_requests'] or counters['db_writes']:raise RuntimeError('Warm game info performed provider work or writes')
                            if 'SENTINEL' in json.dumps(result):raise RuntimeError('Game info exposed raw source evidence')
                            for identity in counters:
                                sql=sql_patterns.get(identity.removeprefix('sql:'),'') if identity.startswith('sql:') else ''
                                if 'catalogue_metadata_snapshots.payload' in sql:raise RuntimeError('Game info hydrated raw provider evidence')
                            return result
                        if label=='game_ratings':
                            result=await request(path,params)
                            ratings=result['ratings']
                            if ratings['steam_app_id']!='9000000' or ratings['all_time']['total']!=1000 or ratings['recent']['total']!=100 or ratings['critic']['score']!=94:
                                raise RuntimeError('Cached game ratings lost identity or independent components')
                            if not result['status']['complete'] or result['status']['pending']:
                                raise RuntimeError('Cached game ratings were requeued')
                            if counters['provider_requests'] or counters['db_writes']:raise RuntimeError('Warm ratings performed provider work or writes')
                            if 'SENTINEL' in json.dumps(result):raise RuntimeError('Ratings exposed raw evidence')
                            for identity in counters:
                                sql=sql_patterns.get(identity.removeprefix('sql:'),'') if identity.startswith('sql:') else ''
                                if 'catalogue_metadata_snapshots.payload' in sql:raise RuntimeError('Ratings hydrated raw provider evidence')
                            return result
                        if label=='game_time_to_beat':
                            result=await request(path,params)
                            if result['estimates']['main_sides_seconds']!=7200 or not result['status']['complete']:
                                raise RuntimeError('Cached game estimates changed identity or units')
                            if counters['provider_requests'] or counters['db_writes']:raise RuntimeError('Cached estimate read performed work')
                            if 'TIME_EVIDENCE_SENTINEL' in json.dumps(result):raise RuntimeError('Raw estimate evidence exposed')
                            for identity in counters:
                                sql=sql_patterns.get(identity.removeprefix('sql:'),'') if identity.startswith('sql:') else ''
                                if 'catalogue_metadata_snapshots.payload,' in sql or 'catalogue_metadata_snapshots.payload FROM' in sql:
                                    raise RuntimeError('Estimate read hydrated raw source evidence')
                            return result
                        if label in ('game_company_availability','game_person_availability','person_tab_availability'):
                            result=await request(path,params)
                            expected={'movie':'unavailable','series':'unavailable','game':'available'} if label=='game_company_availability' else {'movie':'available','series':'empty','game':'available'}
                            if label=='person_tab_availability':
                                states=result['roles']
                                expected={'actor':expected,'staff':dict.fromkeys(('movie','series','game'),'empty')}
                            else:
                                states=result['domains']
                            if states!=expected or result['pending']:
                                raise RuntimeError('Availability lost known Games or invented a negative')
                            if counters['provider_requests'] or counters['db_writes']:raise RuntimeError('Cached availability performed provider work or writes')
                            for identity in counters:
                                sql=sql_patterns.get(identity.removeprefix('sql:'),'') if identity.startswith('sql:') else ''
                                if any(f'{table}.payload{suffix}' in sql for table in ('catalogue_metadata_snapshots','catalogue_contributor_evidence') for suffix in (',',' FROM')):
                                    raise RuntimeError('Availability hydrated a full provider snapshot')
                            return result
                        if label=='game_company_cached':
                            result=await request(path,params)
                            if result.get('tab_domains')!={'movie':'unavailable','series':'unavailable','game':'available'}:
                                raise RuntimeError('Cached company lost its server-rendered media choices')
                            if result['known_works']!=args.local_titles or len(result['works'])!=min(24,args.local_titles):
                                raise RuntimeError('Company portfolio lost its full works or bounded page')
                            state=result.get('game_company_status')
                            if not state or not state['complete'] or state['pending']:raise RuntimeError('Cached company was requeued')
                            if counters['provider_requests'] or counters['db_writes']:raise RuntimeError('Cached company read performed provider work or writes')
                            if 'COMPANY_RAW_SENTINEL' in json.dumps(result):raise RuntimeError('Company read transferred raw source evidence')
                            for identity in counters:
                                sql=sql_patterns.get(identity.removeprefix('sql:'),'') if identity.startswith('sql:') else ''
                                if 'catalogue_metadata_snapshots.payload,' in sql or 'catalogue_metadata_snapshots.payload FROM' in sql:
                                    raise RuntimeError('Company read hydrated a full provider snapshot')
                            return result
                        if label=='game_offers':
                            result=await request(path,params)
                            if (result['country'],result['country_source'],result['steam_app_id'])!=('GB','account','9000000'):
                                raise RuntimeError('Offer hint replaced the saved account country')
                            if len(result['offers'])!=1 or result['offers'][0]['current']['currency']!='GBP' or result['status']['pending']:
                                raise RuntimeError('Cached offer selected another country or requeued a fresh price')
                            if counters['provider_requests'] or counters['db_writes']:raise RuntimeError('Warm offers performed provider work or writes')
                            if 'SENTINEL' in json.dumps(result):raise RuntimeError('Offer exposed source evidence')
                            for identity in counters:
                                sql=sql_patterns.get(identity.removeprefix('sql:'),'') if identity.startswith('sql:') else ''
                                if 'catalogue_steam_prices.payload' in sql or 'catalogue_metadata_snapshots.payload' in sql:
                                    raise RuntimeError('Offer hydrated raw provider evidence')
                            return result
                        if label.startswith('game_statistics'):
                            if label=='game_statistics_rebuild':
                                from models.game_statistics import GameStatsState
                                from sqlalchemy import update
                                async with fixture.Session() as db:
                                    await db.execute(update(GameStatsState).where(GameStatsState.user_id==viewer.id).values(
                                        payload=None,source_revision=GameStatsState.source_revision+1,next_due_at=game_statistics.now()))
                                    await db.commit()
                                if await game_statistics.run_due(fixture.Session)!=1:raise RuntimeError('Statistics rebuild was not published')
                            result=await request(path,params)
                            if result['status']!='ready':raise RuntimeError('Cached Games statistics were not ready')
                            played=args.local_titles-(args.local_titles+4)//5
                            if label in ('game_statistics_overview','game_statistics_rebuild'):
                                if result['data']['totals']['listed_games']!=args.local_titles or result['data']['totals']['played_games']!=played:
                                    raise RuntimeError('Statistics lost parent counts or included Planned games in played totals')
                            else:
                                # Combined/default matrices also seed one
                                # shared portfolio actor across these games.
                                groups=played+int(bool(game_contributor_id and played))
                                if (result['total'],len(result['data']),result['has_more']) != ((min(30,groups),min(30,groups),False) if not args.baseline_ref else (groups,min(24,max(0,groups-(24 if params.get('page')==2 else 0))),params.get('page',1)*24<groups)):
                                    raise RuntimeError('Statistics lost full contributor coverage or bounded paging')
                                times=[row['recorded_seconds'] for row in result['data']]
                                if times!=sorted(times,reverse=True):raise RuntimeError('Statistics sorted only a truncated subset')
                            if counters['provider_requests'] or label!='game_statistics_rebuild' and counters['db_writes']:raise RuntimeError('Cached statistics performed provider work or writes')
                            if 'STATS_RAW_SENTINEL' in json.dumps(result):raise RuntimeError('Statistics exposed source credit evidence')
                            return result
                        if label=='game_children':
                            result=await request(path,params)
                            if result['total']!=args.local_titles or len(result['results'])!=min(24,args.local_titles):
                                raise RuntimeError('DLC paging lost collection coverage')
                            if any(row['game_class']!='expansion' for row in result['results']):
                                raise RuntimeError('DLC category ordering did not prioritize expansions')
                            if counters['provider_requests'] or counters['db_writes']:raise RuntimeError('DLC read performed provider work or writes')
                            return result
                        if label=='game_search_prefix':
                            result=await request(path,params)
                            if [row['igdb_id'] for row in result['results']]!=[119133] or counters['provider_requests']!=2:
                                raise RuntimeError('Partial-title fallback lost the matching game or exceeded its provider bound')
                            return result
                        if label.startswith('game_person'):
                            result=await request(path,params)
                            status=result['game_person_status'] if label=='game_person_cached' else result['status'] if label=='game_person_review' else result
                            if label=='game_person_review':
                                if not result['ready'] or result['total']!=1000 or len(result['results'])!=50 or not result['has_more']:
                                    raise RuntimeError('Admin review lost cached game coverage or page bounds')
                                if [row['imdb_id'] for row in result['results']]!=[f'tt{i}' for i in range(50)]:
                                    raise RuntimeError('Admin review changed source ordering')
                            if not status['complete'] or status['pending']:raise RuntimeError('Cached person source was unnecessarily requeued')
                            if label=='game_person_cached' and (result['known_works']!=args.local_titles or result['description']!='Benchmark cached biography.'):
                                raise RuntimeError('Person component lost the existing game works or cached profile')
                            if label=='game_person_roles' and (len(result.get('roles',[]))!=len(role_work_ids)
                                or {row['id'] for row in result['roles']}!=set(role_work_ids)
                                or any(len(row['characters'])!=1 for row in result['roles'])):
                                raise RuntimeError('Caption projection lost displayed identity or character evidence')
                            if counters['provider_requests'] or counters['db_writes']:raise RuntimeError('Cached person reads performed provider work or writes')
                            if 'SOURCE_EVIDENCE_SENTINEL' in json.dumps(result):raise RuntimeError('Person read exposed raw source evidence')
                            for identity in counters:
                                sql=sql_patterns.get(identity.removeprefix('sql:'),'') if identity.startswith('sql:') else ''
                                if 'catalogue_metadata_snapshots.payload,' in sql or 'catalogue_metadata_snapshots.payload FROM' in sql:
                                    raise RuntimeError('Person read hydrated a full cached filmography')
                            return result
                        if label.startswith('game_people'):
                            result=await request(path,params)
                            rows=result['results']['actor']
                            if len(rows)!=1 or rows[0]['key']!=f'catalogue:{game_contributor_id}' or not rows[0]['url'].endswith('?media_type=game'):
                                raise RuntimeError('Verified game-only actor did not survive contributor search')
                            if 'statement' in json.dumps(result):raise RuntimeError('Game search exposed raw source evidence')
                            return result
                        if label.startswith('game_contributor'):
                            first=await request(path,params)
                            if first['known_works']!=args.local_titles or first['list_count']!=args.local_titles:
                                raise RuntimeError('Game contributor counts lost complete collection membership')
                            works=first['works']
                            if label=='game_contributor_pages' and first['has_more']:
                                second=await request(path,{**params,'page':2,'source':'local','cursor':first['next_cursor']})
                                works+=second['works']
                                if len(works)!=min(48,args.local_titles) or len({row['id'] for row in works})!=len(works):
                                    raise RuntimeError('Game contributor continuation lost or repeated works')
                            if any(row['entry'] is not None or row['type']!='game' for row in works) or 'statement' in json.dumps(first):
                                raise RuntimeError('Game contributor projection exposed full editor/source evidence')
                            return {**first,'works':works}
                        if label=='game_credits':
                            result=await request(path,params)
                            actors=[person for person in result['people'] if person['kind']=='actor']
                            expected_cast=30 if args.baseline_ref else 24
                            if len(actors)!=expected_cast or len(result['game_characters'])!=100 or sum(len(person.get('performances',[])) for person in actors)!=expected_cast*3:
                                raise RuntimeError('Game credit projection lost cast, independent characters or performance associations')
                            if 'statement' in json.dumps(result):raise RuntimeError('Raw source credit evidence leaked into the detail payload')
                            return result
                        if label=='game_browse_partial_search':
                            result=await request(path,params);rows=list(result['results'])
                            for _ in range(2):
                                if not result['has_more']:raise RuntimeError('Partial game search exhausted before its broader window')
                                result=await request(path,{**params,'cursor':result['cursor']});rows.extend(result['results'])
                            ids=[row['igdb_id'] for row in rows]
                            if ids!=list(range(8000000,8000144,2)) or any(not row['title'].startswith('Elden Ring') for row in rows):
                                raise RuntimeError('Partial game search lost, repeated or admitted unrelated candidates')
                            return {**result,'results':rows}
                        if label=='game_browse_critic':
                            from core.game_source_cache import _flights
                            critic_clock['start']=time.perf_counter()
                            first=await request(path,params)
                            counters['first_response_ms']=round((time.perf_counter()-critic_clock['start'])*1000,2)
                            counters['first_response_pending']=bool(first.get('verification_pending'))
                            if first['results'] and 'first_verified_ms' not in counters:
                                counters['first_verified_ms']=counters['first_response_ms']
                            tasks=[task for key,task in list(_flights.items()) if key[0]==id(fixture.Session)]
                            if tasks:await asyncio.gather(*tasks)
                            result=await request(path,params) if first.get('verification_pending') or tasks else first
                            expected=[8000000+i for i in range(48) if i%7 and i%3==0]
                            if [r['igdb_id'] for r in result['results']]!=expected or any(r['metacritic']<80 for r in result['results']):
                                raise RuntimeError('Critic verification changed exact score eligibility or Trending order')
                            if result.get('verification_pending') or result.get('verification_error') or not result['partial']:
                                raise RuntimeError('Critic verification failed to settle with honest unknown-score coverage')
                            return result
                        if label in {'game_browse_pages','game_browse_timeline'}:
                            first=await request(path,params)
                            second=await request(path,{**params,'cursor':first['cursor']})
                            ids=[row['igdb_id'] for row in first['results']+second['results']]
                            if len(ids)!=48 or len(set(ids))!=48:
                                raise RuntimeError('Games continuation lost or repeated candidates')
                            if label=='game_browse_timeline':
                                dates=[row.get('release_date') or '' for row in first['results']+second['results']]
                                if dates!=sorted(dates,reverse=True):raise RuntimeError('Timeline dates were not finalized before paging')
                            return {**second,'results':first['results']+second['results']}
                        if path:
                            return await request(path, params)
                        if label.startswith('auto_'):
                            # Model the browser's two-phase request protocol.
                            # Frontend tests separately cover state and cancellation.
                            def empty(row):
                                return not row['results'] and not row.get('has_more') and not row.get('notice')
                            if label == 'auto_browse_empty':
                                values = {'q': 'Fallback Target', 'genres': '18', 'min_score': 7, 'region': 'DE'}
                                result = await request('browse', values)
                                if empty(result):
                                    counters['fallback_requests'] += 1
                                    result = await request('browse', {**values, 'unfiltered': 'true'})
                                return result
                            scopes = ('movie', 'series')
                            rows = await asyncio.gather(*(request('catalog', {
                                'q': 'Fallback Target', 'media_type': kind, 'scan_empty': 'true',
                            }) for kind in scopes))
                            combined_empty = all(empty(row) for row in rows)
                            indices = [index for index in range(2) if (
                                combined_empty if label.startswith('auto_combined_') else empty(rows[index]))]
                            counters['fallback_requests'] += len(indices)
                            broad = await asyncio.gather(*(request('catalog', {
                                'q': 'Fallback Target', 'media_type': scopes[index], 'scan_empty': 'true', 'unfiltered': 'true',
                            }) for index in indices))
                            for index, row in zip(indices, broad):
                                rows[index] = row
                            return {'results': [item for row in rows for item in row['results']]}
                        if label == 'combined_titles':
                            rows = await asyncio.gather(*(request('catalog', {'q': 'Benchmark title', 'media_type': kind}) for kind in ('movie', 'series')))
                            return {'results': [item for row in rows for item in row['results']]}
                        if label == 'details_then_timeline':
                            for identifier in range(1000, 1020):
                                await tmdb.get_movie(identifier, api_key='fixture-provider-key')
                            return await request('browse', {'sort': 'newest', 'region': 'DE', **({'unfiltered': 'true'} if mode == 'show_all' else {})})
                        values = {'q': 'sparse', **({'unfiltered': 'true'} if mode == 'show_all' else {})}
                        if args.browse_window:
                            return await request('browse', {**values, 'window_target': 24})
                        result = await request('browse', values)
                        collected = {}
                        for step in range(6):
                            collected.update(
                                (row.get('release_event') or (row['type'], row.get('tmdb_id') or row.get('id')), row)
                                for row in result['results']
                            )
                            if step == 5 or not result['has_more'] or len(collected) >= 24:
                                break
                            result = await request('browse', {**values, 'page': result['page'] + 1,
                                'source': result['source'], 'cursor': result['cursor']})
                        return {**result, 'results': sorted(collected.values(),
                                key=lambda row: row.get('search_rank', 0), reverse=True)}

                    if args.concurrent_readers > 1:
                        result_field = 'works' if label == 'screen_studio_works' else 'results'
                        async def operation(single_operation=operation, result_field=result_field):
                            async def read(reader):
                                token = request_viewer.set(reader)
                                started = time.perf_counter()
                                try:
                                    result = await single_operation()
                                    return result, (time.perf_counter() - started) * 1000
                                finally:
                                    request_viewer.reset(token)
                            responses = await asyncio.gather(*(read(reader) for reader in search_viewers))
                            if any(result[result_field] != responses[0][0][result_field] for result, _ in responses):
                                if verification_observation:
                                    # Different snapshots can straddle a commit.
                                    # Require exact equality once workers settle.
                                    counters['progressive_reader_variations'] += 1
                                else:
                                    raise RuntimeError('Equivalent concurrent viewers received different results')
                            durations = sorted(duration for _, duration in responses)
                            counters['reader_p50_ms'] = statistics.median(durations)
                            counters['reader_max_ms'] = durations[-1]
                            return responses[0][0]

                    journey_started=time.perf_counter()
                    await measure(label, mode, 'cold', operation)
                    if label=='game_details_cold':
                        sample=samples[-1]
                        flight=game_metadata._flights.get((id(fixture.engine),'9000000'))
                        if flight:await flight.primary.wait()
                        primary=await request(f'games/works/{first_game.id}/primary',{})
                        if primary['id']!=first_game.id or primary['overview']!='Primary synopsis':
                            raise RuntimeError('Late primary metadata lost canonical content')
                        if any(key in primary for key in ('entry','notes','people','organizations','game_characters')):
                            raise RuntimeError('Public primary publication transferred private or credit payloads')
                        sample['primary_ready_ms']=round((time.perf_counter()-journey_started)*1000,2)
                        sample['primary_payload_bytes']=len(json.dumps(primary).encode())
                        sample['primary_journey_reads']=counters['db_reads']
                        sample['primary_journey_provider_requests']=counters['provider_requests']
                        if flight:await asyncio.shield(flight.task)
                        sample['complete_journey_reads']=counters['db_reads']
                        sample['complete_journey_writes']=counters['db_writes']
                        sample['complete_journey_provider_requests']=counters['provider_requests']
                        if counters['provider_requests']!=2:raise RuntimeError('Cold primary journey duplicated or skipped provider components')
                    if path == 'quick-search/contributors':
                        async def verify(operation=operation):
                            nonlocal verification_observation
                            if args.verification_scheduler:
                                batch = contributor_evidence.run_batch
                                async def isolated_batch(*values, **options):
                                    return await batch(fixture.Session, **options)
                                started = time.perf_counter()
                                with patch.object(contributor_evidence, 'AsyncSessionLocal', fixture.Session), \
                                     patch.object(contributor_evidence, 'run_batch', isolated_batch):
                                    worker = asyncio.create_task(contributor_evidence.scheduler())
                                    verification_observation = True
                                    try:
                                        async with asyncio.timeout(120):
                                            while True:
                                                result = await operation()
                                                for section, rows in result['results'].items():
                                                    if rows:
                                                        counters.setdefault(f'first_{section}_ms', round((time.perf_counter() - started) * 1000, 2))
                                                async with fixture.Session() as db:
                                                    outstanding = await db.scalar(select(ContributorEvidence.native_id).where(
                                                        ContributorEvidence.next_attempt_at.is_not(None)).limit(1))
                                                if outstanding is None and not result.get('verification_pending'):
                                                    verification_observation = False
                                                    return await operation() if args.concurrent_readers > 1 else result
                                                await asyncio.sleep(.2)
                                    finally:
                                        verification_observation = False
                                        worker.cancel()
                                        await asyncio.gather(worker, return_exceptions=True)
                            for _ in range(20):
                                async with fixture.Session() as db:
                                    jobs = list(await db.scalars(select(ContributorEvidence).where(ContributorEvidence.next_attempt_at.is_not(None))))
                                    for job in jobs:
                                        job.next_attempt_at = contributor_evidence.now()
                                    await db.commit()
                                if not jobs:
                                    result = await operation()
                                    if not result.get('verification_pending'):
                                        return result
                                    continue
                                await contributor_evidence.run_batch(fixture.Session)
                            return await operation()
                        await measure(label, mode, 'verification_worker', verify)
                    for _ in range(args.rounds):
                        await measure(label, mode, 'warm', operation)
                    if path == 'quick-search/contributors':
                        # Expiry is an intentional refresh, not a repeated slow
                        # check within the same validity window.
                        async with fixture.Session() as db:
                            for job in await db.scalars(select(ContributorEvidence)):
                                job.expires_at = contributor_evidence.now() - timedelta(seconds=1)
                            await db.commit()
                        await measure(label, mode, 'expired', operation)
        output = {'environment': 'controlled ASGI routes + disposable PostgreSQL; auth dependency stub',
                  'fixture_key': fixture_key_value, 'fixture_reused': fixture_reused,
                  'fixture_setup_components': setup_components,
                  'local_titles': args.local_titles, 'credit_works_per_section': args.credit_works,
                  'contributor_relevance': not args.skip_contributor_relevance,
                  'provider_delay_ms': args.provider_delay_ms, 'rounds': args.rounds,
                  'concurrent_readers': args.concurrent_readers,
                  'verification_scheduler': args.verification_scheduler, 'provider_jitter_ms': args.provider_jitter_ms,
                  'studio_query': args.studio_query if studio_fixture else None,
                  'active_search_demand': args.active_search_demand,
                  'baseline_ref': args.baseline_ref, 'sql_patterns': sql_patterns, 'samples': samples}
        output['primary_blocking_reference']=args.primary_blocking_reference
        target = ROOT / args.output
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(json.dumps(output, indent=2), encoding='utf-8')
        if args.reuse_fixture:
            FIXTURE_CACHE_DIR.mkdir(parents=True, exist_ok=True)
            manifest.write_text(json.dumps({
                'fixture_key': fixture_key_value,
                'version': FIXTURE_VERSION,
                'setup_components': setup_components,
                'cases': sorted(set(args.case or ())),
                'local_titles': args.local_titles,
                'credit_works': args.credit_works,
            }, indent=2), encoding='utf-8')
        print(f'Recorded {len(samples)} samples in {target}')
        for mode in ('curated', 'floor_disabled', 'show_all'):
            for label, _, _ in cases:
                rows = [r for r in samples if r['mode'] == mode and r['case'] == label]
                cold = rows[0]
                warm = [r for r in rows if r['state'] == 'warm']
                print(mode, label, cold['ms'], round(statistics.median(r['ms'] for r in warm), 2),
                      cold.get('db_reads', 0), cold.get('provider_requests', 0))
    finally:
        await tmdb.close()
        await fixture.asyncTearDown()


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--output', required=True)
    parser.add_argument('--reuse-fixture', action='store_true',
        help='Reuse a fixture manifest when its migration and seed version key is fresh.')
    parser.add_argument('--rebuild-fixture', action='store_true',
        help='Invalidate the cached fixture key before setup.')
    parser.add_argument('--rounds', type=int, default=3)
    parser.add_argument('--browse-window', action='store_true',
        help='Use the single-request API for the sparse viewport case.')
    parser.add_argument('--pipeline-people',type=int,choices=(1,2,3),default=2)
    parser.add_argument('--provider-delay-ms', type=float, default=50)
    parser.add_argument('--provider-jitter-ms', type=float, default=0,
        help='Add repeatable 0/1/2/3 multiples per contributor to controlled provider delay')
    parser.add_argument('--verification-scheduler', action='store_true',
        help='Run the real verification scheduler, continuation waits and 200ms API observations instead of forcing jobs due')
    parser.add_argument('--studio-fixture', help='Replay public first/full studio evidence from a JSON capture instead of synthetic studio works')
    parser.add_argument('--studio-query', help='Select a captured studio query with --studio-fixture')
    parser.add_argument('--active-search-demand', action='store_true',
        help='Send stable per-viewer search generations through the real demand admission and renewal path')
    parser.add_argument('--baseline-ref', help='Load benchmarked modules from a trusted local commit SHA')
    parser.add_argument('--critic-blocking-reference',action='store_true',
        help='Compare the same critic workload while waiting for its full page; not a historical checkout replay')
    parser.add_argument('--primary-blocking-reference',action='store_true',
        help='Compare the same cold primary workload with the former 15-second SSR wait; not a full historical checkout replay')
    parser.add_argument('--edge-cases-only', action='store_true')
    parser.add_argument('--filters-only', action='store_true')
    parser.add_argument('--stress-only', action='store_true')
    parser.add_argument('--local-titles', type=int, default=400)
    parser.add_argument('--credit-works', type=int, default=80)
    parser.add_argument('--contributors-only', action='store_true')
    parser.add_argument('--skip-contributor-relevance', action='store_true')
    parser.add_argument('--stage-timings', action='store_true',
        help='Record inclusive contributor stage durations; nested/parallel timings are not additive')
    parser.add_argument('--concurrent-readers', type=int, choices=range(1, 17), default=1,
        help='Run screen contributor or sparse viewport operations for distinct viewers with equivalent policies')
    parser.add_argument('--case', action='append', help='Restrict to named cases; repeat for several')
    # Cold cases must not inherit another run's on-disk browse snapshots.
    with TemporaryDirectory() as data_dir:
        from core.config import settings
        with patch.object(settings, 'data_dir', Path(data_dir)):
            asyncio.run(main(parser.parse_args()))
