# ruff: noqa: F401,F403,F405,F722,F811
from ._shared import *

async def run_imdb_first_pass(
    sessions,
    mirror_path: str | Path,
    *,
    bind_batch_size: int = 250,
    outcome_batch_size: int = 2000,
    reserved: bool = False,
    reconcile_only: bool = False,
    confirmed_missing: frozenset[str] = frozenset(),
    yield_seconds: float = 0.0,
    on_progress=None,
) -> dict:
    """Authoritative IMDb-first pass across all local IMDb videoGame titles, followed by bulk unmapped sweep."""
    mirror = LocalIGDBMirror(mirror_path)
    mirror_count = await asyncio.to_thread(mirror.load)
    igdb_by_slug = {
        raw['slug']: gid
        for gid, raw in mirror.games.items()
        if isinstance(raw.get('slug'), str) and raw['slug']
    }
    refs = LocalReferenceIndex()
    ref_summary = await refs.load(sessions)

    async with sessions() as db:
        claimed_titles = await _claimed_titles(db)
        unsettled = (await db.execute(
            select(MetadataSnapshot.entity_id, CatalogueIdentity.external_id)
            .outerjoin(CatalogueIdentity, (CatalogueIdentity.entity_id == MetadataSnapshot.entity_id)
                       & (CatalogueIdentity.namespace == 'imdb.title'))
            .where(MetadataSnapshot.provider == 'imdb', MetadataSnapshot.kind == JOB,
                   MetadataSnapshot.coverage['state'].astext.in_(('conflict', 'unresolved')),
                   MetadataSnapshot.next_attempt_at.is_(None), MetadataSnapshot.lease_token.is_(None))
        )).all()
        pending_review = {wid for wid, tid in unsettled if not tid}
        recheck = {tid: wid for wid, tid in unsettled if tid}
        beta_rows = (
            await db.execute(
                text(
                    """
                    SELECT ci.external_id, e.id, e.attributes, e.updated_at, e.created_at,
                           EXISTS(
                               SELECT 1 FROM catalogue_identities i2
                               WHERE i2.entity_id = e.id AND i2.namespace = 'imdb.title'
                           ) AS has_imdb
                    FROM catalogue_identities ci
                    JOIN catalogue_entities e ON e.id = ci.entity_id
                    WHERE e.kind = 'game' AND ci.namespace = 'igdb.game'
                      AND ci.external_id ~ '^[1-9][0-9]*$'
                    """
                )
            )
        ).all()
        igdb_to_work = {
            int(row[0]): (int(row[1]), row[2] or {}, row[3], row[4], bool(row[5]))
            for row in beta_rows
        }

        shared = set(await db.scalars(shared_editions()))
        reviewed = await _reviewed_candidates(db, refs)
        excluded = await _primary_exclusions(db, mirror, igdb_to_work)

    stats = Counter()
    stats['excluded_non_detail'] = await _retire_non_detail_jobs(sessions, excluded)
    proposals = {}
    collisions = set()
    misses = {}
    parent_batch: list[tuple[str, int, dict]] = []
    bound_works: set[int] = {wid for wid, _, _, _, has_imdb in igdb_to_work.values() if has_imdb} | shared
    needs_live_works: set[int] = set()
    unresolved_works: set[int] = set()
    live_priority = int(Priority.AUTOMATIC if reserved else Priority.FINISH)

    for idx, (title_id, t_val) in enumerate(refs.imdb_by_id.items(), 1):
        stats['imdb_scanned'] += 1
        if title_id in recheck:
            if recheck[title_id] in excluded:
                continue
            await _recheck_binding(sessions, recheck[title_id], t_val, mirror, refs, igdb_by_slug, stats)
            continue
        if title_id in claimed_titles:
            stats['imdb_already_bound'] += 1
            continue
        action, info = _evaluate_imdb_title(title_id, t_val, mirror, refs, igdb_by_slug)
        if action == 'bind':
            gid = info['igdb_id']
            entry = igdb_to_work.get(gid)
            if entry is None:
                stats['verified_not_in_beta'] += 1
                continue
            work_id, attrs, _, _, has_imdb = entry
            if work_id in excluded:
                stats['not_primary'] += 1
                continue
            if has_imdb or work_id in bound_works:
                stats['work_already_bound'] += 1
                continue
            raw = mirror.games[gid]
            if (str(attrs.get('igdb_id') or gid) != str(gid) or mobile_only(attrs)
                    or (info['source'] == 'wikidata' and t_val.get('year') and years(raw)
                        and t_val['year'] < min(years(raw)))):
                unresolved_works.add(work_id)
                stats['version_review'] += 1
                continue
            if predates_version(info['header'], attrs):
                needs_live_works.add(work_id)
                stats['imdb_predates_version'] += 1
                continue
            if work_id in proposals:
                collisions.add(work_id)
                unresolved_works.add(work_id)
                continue
            proposals[work_id] = (work_id, info['source'], title_id, info['evidence'])
        elif action == 'no_candidate':
            stats['imdb_no_candidate'] += 1
            # Empty searches alone miss translations and transliterations.
            if title_id in confirmed_missing and refs.wiki_is_complete and not refs.wiki_by_imdb_id.get(title_id):
                misses[title_id] = t_val
        elif action == 'projected_unresolved':
            entry = igdb_to_work.get(info['igdb_id'])
            if entry:
                unresolved_works.add(entry[0])
            stats['imdb_projected_unresolved'] += 1
        elif action == 'parent':
            entry = igdb_to_work.get(info['parent_igdb_id'])
            if entry is not None and entry[0] not in excluded:
                parent_work_id = entry[0]
                parent_batch.append((info['title_id'], parent_work_id, info['proof']))
                if len(parent_batch) >= bind_batch_size:
                    await _flush_parent_participations(sessions, parent_batch, stats)
                    parent_batch.clear()
                    if yield_seconds > 0:
                        await asyncio.sleep(yield_seconds)
        elif action == 'corroborate':
            stats['imdb_needs_corroboration'] += 1
            for gid in info.get('igdb_ids', ()):
                entry = igdb_to_work.get(gid)
                if entry and (entry[0], str(gid), title_id) in reviewed:
                    stats['reviewed_candidate'] += 1
                    continue
                if entry and not entry[4] and entry[0] not in bound_works:
                    needs_live_works.add(entry[0])
        elif action == 'unresolved':
            stats['imdb_unresolved'] += 1
            for gid in info.get('igdb_ids', ()):
                entry = igdb_to_work.get(gid)
                if entry and (entry[0], str(gid), title_id) in reviewed:
                    stats['reviewed_candidate'] += 1
                    continue
                if entry and not entry[4] and entry[0] not in bound_works:
                    unresolved_works.add(entry[0])
        else:
            stats[f'imdb_{action}'] += 1

        if idx % 10000 == 0 and on_progress:
            await on_progress({'stage': 'imdb_pass', **dict(stats)})

    async with sessions() as db:
        await _check_generations(db, refs)

    # Resolve reverse collisions across the entire generation before publishing
    # anything. Batch boundaries and reference scan order cannot pick a winner.
    stats['competing_titles'] = len(collisions)
    bind_batch = [row for wid, row in proposals.items() if wid not in collisions]
    bound_works.update(proposals.keys() - collisions)
    for offset in range(0, len(bind_batch), bind_batch_size):
        await _flush_bindings(sessions, bind_batch[offset:offset + bind_batch_size], stats)
        if yield_seconds > 0:
            await asyncio.sleep(yield_seconds)
    stats['no_igdb'] = await _record_empty_searches(sessions, misses, refs)
    stats['steam_only'] = await _exclude_steam_only_jobs(sessions)
    if parent_batch:
        await _flush_parent_participations(sessions, parent_batch, stats)
        parent_batch.clear()

    if on_progress:
        await on_progress({'stage': 'imdb_pass_done', **dict(stats), 'needs_live_works': len(needs_live_works)})

    # Queue only the corroboration/edge-case works for live workers
    needs_live_works.difference_update(excluded)
    unresolved_works.difference_update(excluded)
    live_list = [] if reconcile_only else sorted(needs_live_works - bound_works - collisions)
    for offset in range(0, len(live_list), 1000):
        await _flush_live_queue(sessions, live_list[offset:offset + 1000], priority=live_priority)
        if yield_seconds > 0:
            await asyncio.sleep(yield_seconds)
    stats['queued_live_works'] = len(live_list)

    # Fast bulk unmapped sweep for remaining unbound IGDB games not yet settled for (imdb_gen, wiki_gen)
    stamp = now()
    cursor = 0
    outcome_batch: list[dict] = []
    obs_updates: list[tuple[int, dict]] = []
    exclude_works = bound_works | (needs_live_works - collisions) | excluded.keys()

    while True:
        async with sessions() as db:
            rows = (
                await db.execute(
                    text(
                        """
                        SELECT e.id, e.attributes, e.updated_at, e.created_at,
                               min(ci.external_id) AS igdb_id,
                               (SELECT s.coverage->>'dataset_generation'
                                FROM catalogue_metadata_snapshots s
                                WHERE s.provider='imdb' AND s.kind='game_credit_job' AND s.external_id = e.id::text
                                  AND s.coverage->>'state' IN ('unmapped', 'unresolved', 'excluded', 'conflict')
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
                          AND (NOT :reconcile OR EXISTS (
                              SELECT 1 FROM catalogue_metadata_snapshots j
                              WHERE j.provider='imdb' AND j.kind='game_credit_job'
                                AND j.external_id=e.id::text AND j.coverage->>'state'='unresolved'
                                AND j.next_attempt_at IS NULL AND j.error_code IS NULL
                          ))
                          AND NOT EXISTS (
                              SELECT 1 FROM catalogue_identities i2
                              WHERE i2.entity_id = e.id AND i2.namespace = 'imdb.title'
                          )
                        GROUP BY e.id
                        ORDER BY e.id
                        LIMIT 5000
                        """
                    ),
                    {'cursor': cursor, 'stamp': stamp, 'reconcile': reconcile_only},
                )
            ).all()
        if not rows:
            break
        cursor = int(rows[-1][0])

        for work_id, attrs, updated_at, created_at, igdb_id, settled_gen, settled_wiki in rows:
            if work_id in exclude_works or (reconcile_only and (
                    work_id not in pending_review or work_id in unresolved_works or not refs.wiki_is_complete)):
                continue
            if not igdb_id.isdigit() or int(igdb_id) not in mirror.games:
                stats['outside_mirror'] += 1
                continue
            if work_id not in unresolved_works and settled_gen == refs.imdb_generation and (
                not refs.wiki_is_complete or settled_wiki == refs.wiki_generation
            ):
                stats['sweep_already_settled'] += 1
                continue
            attrs = attrs or {}
            state = 'unresolved' if work_id in unresolved_works else (
                'unmapped' if capabilities(attrs).searchable else 'excluded'
            )
            stats[f'sweep_{state}'] += 1
            recheck_release = type('Rel', (), {'attributes': attrs, 'created_at': created_at})()
            expires = content_recheck(recheck_release, stamp)
            if created_at and created_at + timedelta(days=30) > stamp:
                expires = min(expires, stamp + timedelta(days=7))
            cov = {'state': state, 'complete': False, 'retry_mode': 'on_demand'}
            payload = {'state': state, 'complete': False}
            if state == 'unmapped' and refs.wiki_is_complete:
                raw = mirror.games.get(int(igdb_id)) if igdb_id and igdb_id.isdigit() else None
                raw_names = _igdb_names(raw) if raw else ([attrs.get('name')] if attrs.get('name') else [])
                local_miss = {
                    'dataset_generation': refs.imdb_generation,
                    'local_revision': updated_at.isoformat(),
                    'names': sorted({spelling(n) for n in raw_names if spelling(n)}),
                }
                cov.update(
                    checked_no_connection=True,
                    lookup_names=local_miss['names'],
                    dataset_generation=refs.imdb_generation,
                    wiki_generation=refs.wiki_generation,
                )
                payload['local_miss'] = local_miss
                obs_updates.append((
                    work_id,
                    {
                        'igdb_id': str(attrs.get('igdb_id') or igdb_id),
                        'dataset_generation': refs.imdb_generation,
                        'local_revision': local_miss['local_revision'],
                        'access_revision': settings.imdb_title_credit_access_revision,
                        'expires_at': expires.replace(tzinfo=timezone.utc).timestamp(),
                    },
                ))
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
            if len(outcome_batch) >= outcome_batch_size:
                await _flush_outcomes(sessions, outcome_batch, obs_updates)
                outcome_batch.clear()
                obs_updates.clear()
                if yield_seconds > 0:
                    await asyncio.sleep(yield_seconds)

    if outcome_batch or obs_updates:
        await _flush_outcomes(sessions, outcome_batch, obs_updates)
        outcome_batch.clear()
        obs_updates.clear()

    return {'direction': 'imdb', 'mirror_games': mirror_count, 'references': ref_summary, 'stats': dict(stats)}

async def run_steam_corroboration_pass(
    sessions,
    mirror_path: str | Path,
    *,
    bind_batch_size: int = 50,
    outcome_batch_size: int = 1000,
    concurrency: int = 4,
    on_progress=None,
) -> dict:
    """Corroborate Steam-linked year-mismatched IMDb titles using local IGDB + local IMDb principals.

    Skips live IGDB and live IMDb GraphQL completely. Non-Steam and uncorroborated games are settled
    as on-demand unresolved (next_attempt_at=None, expires_at=now) so the bulk queue drains cleanly
    while still allowing a live check if a user visits that game's detail page.
    """
    from core.catalogue_providers import ProviderError
    from core.game_browse_sources import GameBrowseSources
    from core.game_match_support import corroborate
    from core.game_title_match import products

    mirror = LocalIGDBMirror(mirror_path)
    mirror_count = await asyncio.to_thread(mirror.load)
    refs = LocalReferenceIndex()
    ref_summary = await refs.load(sessions)

    async with sessions() as db:
        claimed_titles = await _claimed_titles(db)
        beta_rows = (
            await db.execute(
                text(
                    """
                    SELECT ci.external_id, e.id, e.attributes,
                           EXISTS(
                               SELECT 1 FROM catalogue_identities i2
                               WHERE i2.entity_id = e.id AND i2.namespace = 'imdb.title'
                           ) AS has_imdb
                    FROM catalogue_identities ci
                    JOIN catalogue_entities e ON e.id = ci.entity_id
                    WHERE e.kind = 'game' AND ci.namespace = 'igdb.game'
                      AND ci.external_id ~ '^[1-9][0-9]*$'
                    """
                )
            )
        ).all()
        igdb_to_work = {
            int(row[0]): (int(row[1]), row[2] or {}, bool(row[3]))
            for row in beta_rows
        }
        shared = set(await db.scalars(shared_editions()))
        reviewed = await _reviewed_candidates(db, refs)
        excluded = await _primary_exclusions(db, mirror, igdb_to_work)
        igdb_to_work = {gid: row for gid, row in igdb_to_work.items() if row[0] not in excluded}
        pending_unbound_works = set(
            await db.scalars(
                text(
                    """
                    SELECT s.entity_id
                    FROM catalogue_metadata_snapshots s
                    WHERE s.provider = 'imdb' AND s.kind = 'game_credit_job'
                      AND s.next_attempt_at IS NOT NULL
                      AND s.entity_id IS NOT NULL
                      AND s.coverage->>'mapping_revalidation' IS NULL
                      AND NOT EXISTS (
                          SELECT 1 FROM catalogue_identities ci
                          WHERE ci.entity_id = s.entity_id AND ci.namespace = 'imdb.title'
                      )
                    """
                )
            )
        )

    stats = Counter()
    bound_works: set[int] = {wid for wid, _, has_imdb in igdb_to_work.values() if has_imdb} | shared
    steam_queue: list[tuple[str, dict, list[dict], list[int]]] = []
    steam_works: set[int] = set()
    non_steam_works: set[int] = set()

    for title_id, t_val in refs.imdb_by_id.items():
        if title_id in claimed_titles:
            continue
        header = title_header(t_val)
        current_title = {
            **t_val,
            'id': title_id,
            'title': header['titleText']['text'],
            'year': (header.get('releaseYear') or {}).get('year'),
        }
        cands = mirror.candidates_for_title(current_title)
        if not cands:
            continue
        proof = decide(
            current_title,
            cands,
            complete=True,
            branches=[{'kind': 'local_igdb_mirror', 'complete': True}],
        )
        if proof['status'] != 'unresolved' or not corroboration_useful(proof):
            continue
        names = {spelling(current_title['title']), *[spelling(a) for a in current_title.get('aliases', [])]}
        contenders = set(_contenders(proof))
        selected = [
            r for r in cands
            if spelling(r.get('name')) in names
            and not r.get('version_parent')
            and r['id'] in contenders
            and r['id'] in igdb_to_work
            and not igdb_to_work[r['id']][2]
            and (igdb_to_work[r['id']][0], str(r['id']), title_id) not in reviewed
        ]
        steam_selected = [
            r for r in selected
            if len([u for ns, u in products(r) if ns == 'steam.app']) == 1
        ]
        cand_works = [
            igdb_to_work[gid][0]
            for gid in sorted(contenders)
            if gid in igdb_to_work and not igdb_to_work[gid][2]
        ]
        if not cand_works:
            continue
        if steam_selected and len(selected) <= 4:
            steam_queue.append((title_id, current_title, cands, cand_works))
            steam_works.update(cand_works)
            stats['steam_titles'] += 1
        else:
            non_steam_works.update(cand_works)
            stats['non_steam_titles'] += 1

    # Immediately settle non-Steam pending works as on-demand unresolved (expires_at=now -> live check on visit)
    immediate_on_demand = sorted((non_steam_works & pending_unbound_works) - steam_works - bound_works)
    stamp = now()
    for offset in range(0, len(immediate_on_demand), outcome_batch_size):
        chunk = immediate_on_demand[offset:offset + outcome_batch_size]
        batch_rows = [
            {
                'provider': 'imdb',
                'kind': JOB,
                'external_id': str(wid),
                'entity_id': wid,
                'payload': {'state': 'unresolved', 'complete': False},
                'coverage': {'state': 'unresolved', 'complete': False, 'retry_mode': 'on_demand'},
                'lease_token': None,
                'lease_until': None,
                'next_attempt_at': None,
                'error_code': None,
                'attempts': 0,
                'fetched_at': stamp,
                'expires_at': stamp,
            }
            for wid in chunk
        ]
        await _flush_outcomes(sessions, batch_rows, [])
        stats['settled_on_demand_non_steam'] += len(chunk)

    if on_progress:
        await on_progress({'stage': 'steam_corrob_start', **dict(stats)})

    sources = GameBrowseSources(sessions)
    bind_batch: list[tuple[int, str, str, dict]] = []
    steam_unresolved: dict[int, dict] = {}
    sem = asyncio.Semaphore(max(1, concurrency))
    chunk_size = max(20, max(1, concurrency) * 10)

    async def _fetch_one(item):
        title_id, current_title, cands, cand_works = item
        if title_id in claimed_titles:
            return title_id, current_title, cands, cand_works, None, [], None
        async with sem:
            try:
                extra, deeper = await corroborate(sources, current_title, cands, local_only_steam=True)
                return title_id, current_title, cands, cand_works, extra, deeper, None
            except (ProviderError, TimeoutError) as err:
                return title_id, current_title, cands, cand_works, {}, [], f"steam_err_{getattr(err, 'code', 'timeout')}"
            except Exception:
                return title_id, current_title, cands, cand_works, {}, [], 'steam_err_other'

    done = 0
    for start in range(0, len(steam_queue), chunk_size):
        chunk = steam_queue[start:start + chunk_size]
        results = await asyncio.gather(*(_fetch_one(item) for item in chunk))
        for title_id, current_title, cands, cand_works, extra, deeper, err_key in results:
            done += 1
            if extra is None or title_id in claimed_titles:
                continue
            stats['steam_checked'] += 1
            if err_key:
                stats[err_key] += 1

            bound_this = False
            if extra:
                proof = decide(
                    current_title,
                    cands,
                    complete=True,
                    branches=[{'kind': 'local_igdb_mirror', 'complete': True}],
                    corroboration=extra,
                )
                if proof['status'] == 'verified':
                    gid = proof['igdb_id']
                    raw = mirror.games.get(gid)
                    entry = igdb_to_work.get(gid)
                    if raw and entry and not entry[2] and entry[0] not in bound_works:
                        work_id, attrs, _ = entry
                        games_map = {row['id']: row for row in cands}
                        parent = raw.get('parent_game')
                        if igdb_game_class(raw) in CREDIT_CHILDREN and isinstance(parent, dict) and parent.get('id') not in games_map:
                            parent_raw = mirror.games.get(parent['id'])
                            if parent_raw:
                                games_map[parent['id']] = parent_raw
                        projected = project_game(title_id, raw, games_map, proof['evidence'])
                        header = title_header(refs.imdb_by_id[title_id])
                        if projected['status'] == 'verified' and not predates_version(header, attrs):
                            native = str(gid)
                            scope_names = sorted({
                                spelling(n)
                                for n in [current_title['title'], *current_title.get('aliases', [])]
                                if spelling(n)
                            })
                            proof['evidence'].update(
                                method='title_match',
                                direction='imdb_to_igdb',
                                scope='primary_title',
                                support={
                                    'check_wikidata_generation': True,
                                    'wikidata_generation': refs.wiki_generation,
                                    'wiki_snapshots': [],
                                    'imdb_generation': refs.imdb_generation,
                                    'snapshots': deeper,
                                },
                                dependencies=[
                                    f'imdb:{title_id}',
                                    f'igdb:{native}',
                                    f'wikidata-imdb:{title_id}',
                                    *[f'igdb-name:{name}' for name in scope_names],
                                    *[f'support:{row["provider"]}:{row["kind"]}:{row["key"]}' for row in deeper],
                                ],
                            )
                            evidence = _build_evidence(
                                'matched',
                                title_id,
                                native,
                                {
                                    'title_type': 'videoGame',
                                    'igdb_id': native,
                                    'matching': proof['evidence'],
                                    'imdb_identity': header,
                                    'identity_fetched_at': refs.imdb_observed_at,
                                },
                            )
                            if valid_binding_evidence(evidence, title_id):
                                claimed_titles.add(title_id)
                                bound_works.add(work_id)
                                bind_batch.append((work_id, 'matched', title_id, evidence))
                                bound_this = True
                                stats['steam_bound'] += 1

            if not bound_this:
                now_stamp = now()
                for wid in cand_works:
                    if wid not in bound_works:
                        if wid not in steam_unresolved:
                            stats['settled_on_demand_steam'] += 1
                        steam_unresolved[wid] = {
                            'provider': 'imdb',
                            'kind': JOB,
                            'external_id': str(wid),
                            'entity_id': wid,
                            'payload': {'state': 'unresolved', 'complete': False},
                            'coverage': {'state': 'unresolved', 'complete': False, 'retry_mode': 'on_demand'},
                            'lease_token': None,
                            'lease_until': None,
                            'next_attempt_at': None,
                            'error_code': None,
                            'attempts': 0,
                            'fetched_at': now_stamp,
                            'expires_at': now_stamp,
                        }

            if len(bind_batch) >= bind_batch_size:
                await _flush_bindings(sessions, bind_batch, stats)
                bind_batch.clear()
            if len(steam_unresolved) >= 100:
                await _flush_outcomes(sessions, list(steam_unresolved.values()), [])
                steam_unresolved.clear()

        if on_progress:
            await on_progress({'stage': 'steam_corrob', 'done': done, 'total': len(steam_queue), **dict(stats)})

    if bind_batch:
        await _flush_bindings(sessions, bind_batch, stats)
        bind_batch.clear()
    if steam_unresolved:
        await _flush_outcomes(sessions, list(steam_unresolved.values()), [])
        steam_unresolved.clear()

    return {'mode': 'corroborate_steam', 'mirror_games': mirror_count, 'references': ref_summary, 'stats': dict(stats)}

