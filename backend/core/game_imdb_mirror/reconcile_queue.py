# ruff: noqa: F401,F403,F405,F722,F811
from ._shared import *

async def _flush_outcomes(sessions, batch: list[dict], obs_updates: list[tuple[int, dict]]):
    if not batch and not obs_updates:
        return
    async with sessions() as db:
        if batch:
            await catalogue.write_lock(db)
            bound = set(await db.scalars(select(CatalogueIdentity.entity_id).where(
                CatalogueIdentity.namespace == 'imdb.title',
                CatalogueIdentity.entity_id.in_([row['entity_id'] for row in batch]))))
            batch = [row for row in batch if row['entity_id'] not in bound]
            if not batch:
                return
            stmt = insert(MetadataSnapshot).values(batch)
            written = set(await db.scalars(
                stmt.on_conflict_do_update(
                    constraint='uq_catalogue_snapshot',
                    set_={
                        'payload': stmt.excluded.payload,
                        'coverage': stmt.excluded.coverage,
                        'lease_token': None,
                        'lease_until': None,
                        'next_attempt_at': None,
                        'error_code': None,
                        'attempts': 0,
                        'fetched_at': stmt.excluded.fetched_at,
                        'expires_at': stmt.excluded.expires_at,
                    },
                    where=(func.coalesce(MetadataSnapshot.coverage['state'].astext, '').not_in(('mapped', 'complete', 'conflict'))
                           & MetadataSnapshot.error_code.is_distinct_from('identity_conflict')
                           & MetadataSnapshot.lease_token.is_(None)
                           & MetadataSnapshot.coverage['mapping_revalidation'].astext.is_(None)),
                ).returning(MetadataSnapshot.entity_id)
            ))
            obs_updates = [(wid, obs) for wid, obs in obs_updates if wid in written]
        if obs_updates:
            await db.execute(
                text(
                    """
                    UPDATE catalogue_entities AS e
                    SET game_refresh_observations = coalesce(e.game_refresh_observations, '{}'::jsonb) || v.obs
                    FROM (
                        SELECT (elem->>'id')::int AS id, (elem->'obs')::jsonb AS obs
                        FROM jsonb_array_elements(CAST(:rows AS jsonb)) AS elem
                    ) AS v
                    WHERE e.id = v.id
                    """
                ),
                {'rows': json.dumps([{'id': wid, 'obs': {CREDIT_OBSERVATION: obs}} for wid, obs in obs_updates])},
            )
        await db.commit()

async def _flush_live_queue(sessions, work_ids: list[int], *, priority: int = int(Priority.FINISH)):
    if not work_ids:
        return
    stamp = now()
    demand_until = stamp + timedelta(seconds=30)
    req_cov = requested_coverage(stamp)
    async with sessions() as db:
        demand_rows = [
            {
                'key': job_key('imdb', JOB, wid),
                'origin': priority,
                'priority': priority,
                'owner': 'system',
                'active_until': demand_until,
            }
            for wid in work_ids
        ]
        d_stmt = insert(GameWorkDemand).values(demand_rows)
        await db.execute(
            d_stmt.on_conflict_do_update(
                index_elements=['key'],
                set_={
                    'origin': func.least(GameWorkDemand.origin, d_stmt.excluded.origin),
                    'priority': func.least(GameWorkDemand.priority, d_stmt.excluded.priority),
                    'active_until': func.greatest(GameWorkDemand.active_until, d_stmt.excluded.active_until),
                },
            )
        )
        snap_rows = [
            {
                'provider': 'imdb',
                'kind': JOB,
                'external_id': str(wid),
                'entity_id': wid,
                'next_attempt_at': stamp,
                'coverage': req_cov,
            }
            for wid in work_ids
        ]
        s_stmt = insert(MetadataSnapshot).values(snap_rows)
        await db.execute(
            s_stmt.on_conflict_do_update(
                constraint='uq_catalogue_snapshot',
                set_={
                    'next_attempt_at': stamp,
                    'lease_token': None,
                    'lease_until': None,
                    'error_code': None,
                    'coverage': MetadataSnapshot.coverage.op('||')(req_cov),
                },
                where=(func.coalesce(MetadataSnapshot.coverage['state'].astext, '').not_in(('mapped', 'complete', 'conflict'))
                       & MetadataSnapshot.error_code.is_distinct_from('identity_conflict')
                       & MetadataSnapshot.lease_token.is_(None)
                       & MetadataSnapshot.coverage['mapping_revalidation'].astext.is_(None)),
            )
        )
        await db.commit()

async def run_local_mirror_pass(
    sessions,
    mirror_path: str | Path,
    *,
    bind_batch_size: int = 250,
    outcome_batch_size: int = 2000,
    on_progress=None,
) -> dict:
    """Map every unbound IGDB game in PostgreSQL against the complete local mirror & indexes."""
    mirror = LocalIGDBMirror(mirror_path)
    mirror_count = await asyncio.to_thread(mirror.load)
    refs = LocalReferenceIndex()
    ref_summary = await refs.load(sessions)

    # Pre-load valid child->parent game map and already-bound imdb.title set
    async with sessions() as db:
        shared = set(await db.scalars(shared_editions()))
        claimed_titles = set(
            await db.scalars(
                select(CatalogueIdentity.external_id).where(CatalogueIdentity.namespace == 'imdb.title')
            )
        )
        # Pre-compute child works that have exactly 1 active parent in INDEPENDENT - {'port'}
        parent_rows = (
            await db.execute(
                text(
                    """
                    SELECT r.source_id, count(*) AS cnt,
                           bool_and(p.kind = 'game' AND p.attributes->>'game_class' IN ('game','remake','remaster','expanded_game','standalone_expansion')) AS ok
                    FROM catalogue_relationships r
                    JOIN catalogue_entities s ON s.id = r.source_id
                    JOIN catalogue_entities p ON p.id = r.target_id
                    WHERE s.kind = 'game'
                      AND s.attributes->>'game_class' IN ('dlc','expansion','standalone_expansion','episode')
                      AND r.relation = s.attributes->>'game_class'
                      AND coalesce(r.attributes->>'source_active', 'true') <> 'false'
                    GROUP BY r.source_id
                    """
                )
            )
        ).all()
        valid_children = {int(row[0]) for row in parent_rows if row[1] == 1 and row[2]}

    stats = Counter()
    bind_batch = []
    outcome_batch = []
    obs_updates = []
    live_batch = []
    stamp = now()
    cursor = 0
    scan_size = 5000

    while True:
        async with sessions() as db:
            rows = (
                await db.execute(
                    text(
                        """
                        SELECT e.id, e.attributes, e.updated_at, e.created_at,
                               array_agg(ci.external_id) AS igdb_ids,
                               (SELECT s.coverage->>'dataset_generation'
                                FROM catalogue_metadata_snapshots s
                                WHERE s.provider='imdb' AND s.kind='game_credit_job' AND s.external_id = e.id::text
                                  AND s.coverage->>'state' = 'unmapped'
                                  AND s.next_attempt_at IS NULL
                                  AND s.expires_at > :stamp
                                LIMIT 1) AS settled_gen,
                               (SELECT s.coverage->>'wiki_generation'
                                FROM catalogue_metadata_snapshots s
                                WHERE s.provider='imdb' AND s.kind='game_credit_job' AND s.external_id = e.id::text
                                  AND s.coverage->>'state' = 'unmapped'
                                  AND s.next_attempt_at IS NULL
                                  AND s.expires_at > :stamp
                                LIMIT 1) AS settled_wiki
                        FROM catalogue_entities e
                        JOIN catalogue_identities ci ON ci.entity_id = e.id AND ci.namespace = 'igdb.game'
                        WHERE e.kind = 'game'
                          AND e.id > :cursor
                          AND NOT EXISTS (
                              SELECT 1 FROM catalogue_identities i2
                              WHERE i2.entity_id = e.id AND i2.namespace = 'imdb.title'
                          )
                        GROUP BY e.id
                        ORDER BY e.id
                        LIMIT :lim
                        """
                    ),
                    {'cursor': cursor, 'lim': scan_size, 'stamp': stamp},
                )
            ).all()
        if not rows:
            break
        cursor = int(rows[-1][0])

        for work_id, attrs, updated_at, created_at, igdb_ids, settled_gen, settled_wiki in rows:
            if work_id in shared:
                continue
            stats['scanned'] += 1
            attrs = attrs or {}
            if settled_gen == refs.imdb_generation and (
                not refs.wiki_is_complete or settled_wiki == refs.wiki_generation
            ):
                stats['already_settled'] += 1
                continue
            native_set = set(igdb_ids or [])
            primary = attrs.get('igdb_id')
            if primary is not None and str(primary) in native_set:
                native_set = {str(primary)}
            if len(native_set) != 1:
                stats['multi_igdb_root'] += 1
                live_batch.append(work_id)
                continue
            native = next(iter(native_set))
            slug = attrs.get('slug') or attrs.get('igdb_slug')
            is_valid_child = (
                not mobile_only(attrs)
                and attrs.get('game_class') in CREDIT_CHILDREN
                and work_id in valid_children
            )
            action, info = _evaluate_game(
                work_id, native, slug, attrs, updated_at, created_at, is_valid_child, mirror, refs
            )
            if action == 'bind':
                title_id = info['title_id']
                if title_id in claimed_titles:
                    stats['title_collision'] += 1
                    outcome_batch.append({
                        'provider': 'imdb',
                        'kind': JOB,
                        'external_id': str(work_id),
                        'entity_id': work_id,
                        'payload': {'state': 'conflict', 'complete': False},
                        'coverage': {'state': 'conflict', 'complete': False, 'retry_mode': 'on_demand'},
                        'lease_token': None,
                        'lease_until': None,
                        'next_attempt_at': None,
                        'error_code': None,
                        'attempts': 0,
                        'fetched_at': stamp,
                        'expires_at': stamp + timedelta(days=30),
                    })
                else:
                    claimed_titles.add(title_id)
                    bind_batch.append((work_id, info['source'], title_id, info['evidence']))
            elif action == 'needs_live':
                stats['queued_live'] += 1
                stats[f"live_{info.get('reason', 'other')}"] += 1
                live_batch.append(work_id)
            elif action == 'skip_retry':
                stats['skip_retry'] += 1
            else:
                stats[f'settled_{action}'] += 1
                local_miss = info.get('local_miss')
                checked_no_conn = bool(info.get('checked_no_connection'))
                recheck_release = type('Rel', (), {'attributes': attrs, 'created_at': created_at})()
                expires = content_recheck(recheck_release, stamp)
                if created_at and created_at + timedelta(days=30) > stamp:
                    expires = min(expires, stamp + timedelta(days=7))
                cov = {'state': action, 'complete': False, 'retry_mode': 'on_demand'}
                if checked_no_conn:
                    cov['checked_no_connection'] = True
                if local_miss:
                    cov['lookup_names'] = local_miss['names']
                    cov['dataset_generation'] = local_miss['dataset_generation']
                    if refs.wiki_is_complete and refs.wiki_generation:
                        cov['wiki_generation'] = refs.wiki_generation
                payload = {'state': action, 'complete': False}
                if local_miss:
                    payload['local_miss'] = local_miss
                outcome_batch.append({
                    'provider': 'imdb',
                    'kind': JOB,
                    'external_id': str(work_id),
                    'entity_id': work_id,
                    'payload': payload,
                    'coverage': cov,
                    'lease_token': None,
                    'lease_until': None,
                    'next_attempt_at': None,
                    'error_code': None,
                    'attempts': 0,
                    'fetched_at': stamp,
                    'expires_at': expires,
                })
                if local_miss and checked_no_conn and action == 'unmapped':
                    obs_updates.append((
                        work_id,
                        {
                            'igdb_id': native,
                            'dataset_generation': refs.imdb_generation,
                            'local_revision': local_miss['local_revision'],
                            'access_revision': settings.imdb_title_credit_access_revision,
                            'expires_at': expires.replace(tzinfo=timezone.utc).timestamp(),
                        },
                    ))

            if len(bind_batch) >= bind_batch_size:
                await _flush_bindings(sessions, bind_batch, stats)
                bind_batch.clear()
            if len(outcome_batch) >= outcome_batch_size:
                await _flush_outcomes(sessions, outcome_batch, obs_updates)
                outcome_batch.clear()
                obs_updates.clear()
            if len(live_batch) >= 1000:
                await _flush_live_queue(sessions, live_batch)
                live_batch.clear()

        if bind_batch:
            await _flush_bindings(sessions, bind_batch, stats)
            bind_batch.clear()
        if outcome_batch or obs_updates:
            await _flush_outcomes(sessions, outcome_batch, obs_updates)
            outcome_batch.clear()
            obs_updates.clear()
        if live_batch:
            await _flush_live_queue(sessions, live_batch)
            live_batch.clear()
        if on_progress:
            await on_progress(dict(stats))

    return {'mirror_games': mirror_count, 'references': ref_summary, 'stats': dict(stats)}

