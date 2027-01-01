# ruff: noqa: F401,F403,F405,F722,F811
from ._shared import *
from .datasets_index import LocalIGDBMirror, LocalReferenceIndex

def _contenders(proof):
    """Only queue games still in contention, never all historical namesakes."""
    rows = [r for r in proof['evidence']['candidates'] if not r['edition']]
    if any(r['year_match'] and r['game_class'] != 'unknown' for r in rows):
        # Same exclusion as decide(): incompatible *known* years cannot
        # displace the dated candidate. Undated competitors remain unknown.
        rows = [r for r in rows if r['year_match'] or not r['years']]
    return [r['id'] for r in rows]

def _related_release(title, winner, referenced, item):
    """A shared item can span a distinct remake or a later port of the winner."""
    year = title.get('year')
    if not year or year not in years(winner) or not years(referenced):
        return False
    ids = {snak_value(row.get('mainsnak')) for row in best_claims(item, 'P345')}
    if title['id'] not in ids:
        return False
    if winner['id'] == referenced['id']:
        return len(ids) > 1
    # Some collection add-ons republish an entire older game. Require
    # the explicit collection parent and the full original title as suffix.
    if igdb_game_class(referenced) == 'dlc':
        parent = referenced.get('parent_game')
        prefix, separator, suffix = referenced.get('name', '').partition(':')
        name = spelling(winner.get('name'))
        return bool(isinstance(parent, dict) and parent.get('id') and parent['id'] != winner['id']
                    and igdb_game_class(parent) == 'game' and igdb_game_class(winner) == 'game'
                    and separator and spelling(prefix) == spelling(parent.get('name'))
                    and len(name.split()) >= 4 and name == spelling(suffix) == spelling(title.get('title'))
                    and year == min(years(winner)) and max(years(winner)) < min(years(referenced)))
    def follows(child, parent):
        edge = child.get('parent_game')
        return (igdb_game_class(child) in ('port', 'remake', 'remaster')
                and isinstance(edge, dict) and edge.get('id') == parent['id'])
    return ((follows(referenced, winner) and year < min(years(referenced)))
            or (len(ids) > 1 and follows(winner, referenced) and year > max(years(referenced))))

def _evaluate_imdb_title(
    title_id: str,
    t_val: dict,
    mirror: LocalIGDBMirror,
    refs: LocalReferenceIndex,
    igdb_by_slug: dict[str, int],
    *,
    rechecking=False,
) -> tuple[str, dict]:
    """Pure CPU evaluation of one IMDb videoGame title against complete local IGDB + Wikidata."""
    header = title_header(t_val)
    current_title = {
        **t_val,
        'id': title_id,
        'title': header['titleText']['text'],
        'year': (header.get('releaseYear') or {}).get('year'),
    }

    wiki_items = refs.wiki_by_imdb_id.get(title_id, []) if refs.wiki_is_complete else []
    if wiki_items:
        canonical = {it['id']: it for it in wiki_items}
        if len(canonical) == 1:
            item = next(iter(canonical.values()))
            ref = game_reference(item)
            if ref:
                gid = ref.get('id') if 'id' in ref else igdb_by_slug.get(ref.get('slug', ''))
                raw = mirror.games.get(gid) if gid else None
                if raw is not None:
                    mapped = game_mapping(item, str(raw['id']), raw.get('slug'))
                    if mapped['status'] == 'verified' and mapped['imdb_id'] == title_id:
                        games_map = {raw['id']: raw}
                        parent = raw.get('parent_game')
                        if igdb_game_class(raw) in CREDIT_CHILDREN and isinstance(parent, dict) and parent.get('id'):
                            parent_raw = mirror.games.get(parent['id'])
                            if parent_raw:
                                games_map[parent['id']] = parent_raw
                        projected = project_game(title_id, raw, games_map, mapped['evidence'])
                        later_version = (rechecking and igdb_game_class(raw) in ('remake', 'remaster', 'dlc')
                                         and t_val.get('year') and years(raw) and t_val['year'] < min(years(raw)))
                        if projected['status'] == 'verified' and not later_version:
                            native = str(raw['id'])
                            evidence = _build_evidence(
                                'wikidata',
                                title_id,
                                native,
                                {
                                    'title_type': 'videoGame',
                                    'igdb_id': native,
                                    'wikidata': {
                                        **mapped['evidence'],
                                        'support': {
                                            'check_wikidata_generation': True,
                                            'wikidata_generation': refs.wiki_generation,
                                            'wiki_snapshots': [],
                                        },
                                    },
                                    'mapping_fetched_at': refs.wiki_observed_at,
                                    'identity_fetched_at': refs.imdb_observed_at,
                                    'imdb_identity': header,
                                },
                            )
                            return 'bind', {
                                'source': 'wikidata',
                                'igdb_id': raw['id'],
                                'title_id': title_id,
                                'header': header,
                                'evidence': evidence,
                            }

    candidates = mirror.candidates_for_title(current_title)
    if not candidates and current_title.get('year') and not wiki_items:
        # A long compound sometimes has different word breaks in romanized
        # names. Expand the entire scope again, including aliases and editions.
        original = current_title['title']
        ids = mirror.by_spacing.get(_spacing_key(original), ())
        labels = sorted({mirror.games[gid]['name'] for gid in ids})
        if labels and all(_single_compound(original, name) for name in labels):
            current_title = {**current_title, 'spacing_variants': labels,
                             'aliases': [*current_title.get('aliases', []), *labels]}
            candidates = mirror.candidates_for_title(current_title)
    if not candidates:
        return 'no_candidate', {}

    proof = decide(
        current_title,
        candidates,
        complete=True,
        branches=[{'kind': 'local_igdb_mirror', 'complete': True}],
    )
    # A port can win the year comparison but never own a primary IMDb ID.
    # Let the existing strict parent validator examine it, just like an edition.
    if proof['status'] == 'verified' and igdb_game_class(mirror.games[proof['igdb_id']]) != 'port':
        gid = proof['igdb_id']
        raw = mirror.games[gid]
        games_map = {row['id']: row for row in candidates}
        parent = raw.get('parent_game')
        if igdb_game_class(raw) in CREDIT_CHILDREN and isinstance(parent, dict) and parent.get('id') not in games_map:
            parent_raw = mirror.games.get(parent['id'])
            if parent_raw:
                games_map[parent['id']] = parent_raw
        projected = project_game(title_id, raw, games_map, proof['evidence'])
        if projected['status'] != 'verified':
            return f"projected_{projected['status']}", {'igdb_id': gid, 'reason': projected.get('reason')}
        native = str(gid)
        scope_names = sorted({spelling(n) for n in [current_title['title'], *current_title.get('aliases', [])] if spelling(n)})
        proof['evidence'].update(
            method='title_match',
            direction='imdb_to_igdb',
            scope='primary_title',
            support={
                'check_wikidata_generation': True,
                'wikidata_generation': refs.wiki_generation,
                'wiki_snapshots': [],
                'imdb_generation': refs.imdb_generation,
                'snapshots': [],
            },
            dependencies=[
                f'imdb:{title_id}',
                f'igdb:{native}',
                f'wikidata-imdb:{title_id}',
                *[f'igdb-name:{name}' for name in scope_names],
                *[f'wikidata:{it["id"]}' for it in wiki_items],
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
        if not valid_binding_evidence(evidence, title_id):
            return 'unresolved', {'reason': 'invalid_evidence'}
        return 'bind', {
            'source': 'matched',
            'igdb_id': gid,
            'title_id': title_id,
            'header': header,
            'evidence': evidence,
        }

    proposal = (
        parent_proposal(current_title, candidates, complete=True)
        if any(row.get('version_parent') or igdb_game_class(row) == 'port' for row in candidates)
        else None
    )
    if proposal:
        child_raw = mirror.games.get(proposal['child_igdb_id'])
        parent_raw = mirror.games.get(proposal['parent_igdb_id'])
        if child_raw and parent_raw and not mobile_only(parent_raw):
            scope_names = sorted({spelling(n) for n in [current_title['title'], *current_title.get('aliases', [])] if spelling(n)})
            parent_proof = {
                **proof['evidence'],
                'method': 'title_match',
                'direction': 'imdb_to_igdb',
                'scope': 'parent_participation',
                'variant': {
                    'version': PARENT_VERSION,
                    'child': {k: child_raw[k] for k in IDENTITY_FIELDS if k in child_raw},
                    'parent': {k: parent_raw[k] for k in IDENTITY_FIELDS if k in parent_raw},
                },
                'support': {
                    'check_wikidata_generation': True,
                    'wikidata_generation': refs.wiki_generation,
                    'wiki_snapshots': [],
                    'imdb_generation': refs.imdb_generation,
                    'snapshots': [],
                },
                'dependencies': sorted(set([
                    f'imdb:{title_id}',
                    f'igdb:{child_raw["id"]}',
                    f'igdb:{parent_raw["id"]}',
                    f'wikidata-imdb:{title_id}',
                    *[f'igdb-name:{name}' for name in scope_names],
                ])),
            }
            if automatic_parent_valid(parent_proof):
                vp = variant_parent(child_raw)
                return 'parent', {
                    'title_id': title_id,
                    'parent_igdb_id': parent_raw['id'],
                    'kind': vp['kind'],
                    'title': current_title['title'],
                    'proof': parent_proof,
                }

    if proof['status'] == 'verified':
        return 'projected_unresolved', {'igdb_id': proof['igdb_id'], 'reason': 'edition_or_port'}

    if proof['status'] == 'unresolved':
        action = 'corroborate' if corroboration_useful(proof) else 'unresolved'
        return action, {'igdb_ids': _contenders(proof), 'reason': proof.get('reason')}

    return 'unmapped', {}

async def _flush_parent_participations(sessions, batch, stats):
    from core.game_credit_parents import save_automatic_parent
    for tid, parent_id, proof in batch:
        async with sessions() as db:
            try:
                await save_automatic_parent(db, tid, parent_id, proof)
            except catalogue.IdentityConflict:
                stats['parent_skipped_existing'] += 1
                continue
            await db.commit()
            stats['bound_parent_participation'] += 1

async def _exclude_steam_only_jobs(sessions):
    """Steam-only roots need manual Data Health review before mapping can run."""
    async with sessions() as db:
        await catalogue.write_lock(db)
        jobs = (await db.scalars(select(MetadataSnapshot).where(
            MetadataSnapshot.provider == 'imdb', MetadataSnapshot.kind == JOB,
            MetadataSnapshot.error_code == 'identity_conflict',
            MetadataSnapshot.next_attempt_at.is_(None), MetadataSnapshot.lease_token.is_(None),
            MetadataSnapshot.coverage['mapping_revalidation'].astext.is_(None),
            select(CatalogueIdentity.id).where(CatalogueIdentity.entity_id == MetadataSnapshot.entity_id,
                CatalogueIdentity.namespace == 'steam.app').exists(),
            ~select(CatalogueIdentity.id).where(CatalogueIdentity.entity_id == MetadataSnapshot.entity_id,
                CatalogueIdentity.namespace.in_(('igdb.game', 'imdb.title'))).exists(),
        ).with_for_update(skip_locked=True))).all()
        for job in jobs:
            job.coverage = {'state': 'excluded', 'reason': 'steam_only', 'complete': False, 'retry_mode': 'on_demand'}
            job.payload = {'state': 'excluded', 'reason': 'steam_only', 'complete': False}
            job.error_code, job.attempts = None, 0
            job.fetched_at = job.expires_at = now()
        await db.commit()
        return len(jobs)

async def _claimed_titles(db):
    # Participation and reviewed aliases already own their IMDb title, even
    # when the parent has a different primary identity.
    return set(await db.scalars(
        select(CatalogueIdentity.external_id).where(CatalogueIdentity.namespace == 'imdb.title')
        .union_all(select(MetadataSnapshot.external_id).where(
            MetadataSnapshot.provider == 'imdb', MetadataSnapshot.kind.in_((PARENT_KIND, 'game_credit_alias'))))
    ))

def _empty_search(title, data):
    """Require independent exact, search and broader keyword coverage."""
    branches = data.get('branches') or []
    if (not title.get('year') or title.get('aliases') or data.get('complete') is not True
            or data.get('rows') != [] or not all(b.get('complete') is True for b in branches)):
        return False
    return ({'exact', 'search'} <= {b.get('kind') for b in branches if b.get('name') == title['title']}
            and any(b.get('kind') == 'keyword' and b.get('name') != title['title'] for b in branches))

async def _record_empty_searches(sessions, misses, refs):
    """Keep IMDb-side observations separate from IGDB-side credit jobs."""
    if not misses:
        return 0
    stamp = now()
    async with sessions() as db:
        searches = (await db.execute(select(
            MetadataSnapshot.payload, MetadataSnapshot.fetched_at, MetadataSnapshot.expires_at
        ).where(MetadataSnapshot.provider == 'igdb', MetadataSnapshot.kind == 'game_title_candidates',
                MetadataSnapshot.expires_at > stamp, MetadataSnapshot.error_code.is_(None),
                MetadataSnapshot.payload['rows'] == []))).all()
        by_key = {data['scope_key']: (data, fetched, expires) for data, fetched, expires in searches
                  if data.get('scope_key') and fetched}
        if not by_key:
            return 0
        await catalogue.write_lock(db)
        await _check_generations(db, refs)
        claimed = await _claimed_titles(db)
        rows = []
        for tid, title in misses.items():
            if tid in claimed or title.get('aliases') or not 1 <= len(title['title']) <= 500:
                continue
            key = candidate_scope(title)[2]
            if key not in by_key:
                continue
            data, fetched, expires = by_key[key]
            if _empty_search(title, data):
                rows.append(dict(provider='imdb', kind='game_igdb_check', external_id=tid,
                                 payload={'title': title, 'branches': data['branches'], 'scope_key': key},
                                 coverage={'state': 'NO IGDB', 'reviewed': True, 'dataset_generation': refs.imdb_generation,
                                           'wiki_generation': refs.wiki_generation},
                                 fetched_at=fetched, expires_at=expires))
        if rows:
            stmt = insert(MetadataSnapshot).values(rows)
            await db.execute(stmt.on_conflict_do_update(constraint='uq_catalogue_snapshot',
                set_={k: getattr(stmt.excluded, k) for k in ('coverage', 'payload', 'fetched_at', 'expires_at')}))
            await db.commit()
        return len(rows)

async def _check_generations(db, refs):
    await validate_support(db, {'support': {'imdb_generation': refs.imdb_generation,
        'check_wikidata_generation': True, 'wikidata_generation': refs.wiki_generation}})

async def _recheck_binding(sessions, wid, title, mirror, refs, slugs, stats):
    """Repair a stranded job or refresh the same identity. Never move a binding."""
    from core.game_mapping_lifecycle import revision
    tid = title['id']
    async with sessions() as db:
        await catalogue.write_lock(db)
        job = await db.scalar(select(MetadataSnapshot).where(
            MetadataSnapshot.provider == 'imdb', MetadataSnapshot.kind == JOB,
            MetadataSnapshot.external_id == str(wid), MetadataSnapshot.entity_id == wid,
            MetadataSnapshot.coverage['state'].astext.in_(('conflict', 'unresolved')),
            MetadataSnapshot.lease_token.is_(None), MetadataSnapshot.next_attempt_at.is_(None)
        ).with_for_update(skip_locked=True))
        if not job:
            return
        try:
            work, native, old, _ = await context(db, wid, participation=True)
        except catalogue.IdentityConflict:
            return
        if not old or old.external_id != tid or (old.evidence or {}).get('igdb_id') != native:
            return
        active = await db.scalar(verified_bindings([tid]))
        if old.source != 'reviewed':
            # A conflicting release (including a different live winner) still
            # needs review even when the previous binding is marked active.
            if not title.get('title') or len(title.get('aliases', [])) >= 20:
                return
            key = candidate_scope(title)[2]
            query = GameSourceCache.query('igdb', 'game_title_candidates', key)
            cached = await db.scalar(query.where(MetadataSnapshot.expires_at > now(),
                MetadataSnapshot.error_code.is_(None)).with_for_update(read=True))
            data = cached.payload if cached else None
            if not data or data.get('complete') is not True:
                return
            live = decide(title, data['rows'], complete=True, branches=data['branches'])
            if str(live.get('igdb_id')) != native:
                return
        if not active:
            # Reopening an inactive identity needs agreement from both the
            # complete mirror and a fresh independent live candidate search.
            if (old.source not in ('matched', 'wikidata') or not refs.wiki_is_complete
                    or (old.evidence or {}).get('mapping_state') not in ('stale', 'quarantined')):
                return
            action, info = _evaluate_imdb_title(tid, title, mirror, refs, slugs, rechecking=True)
            if action != 'bind' or str(info['igdb_id']) != native or predates_version(info['header'], work.attributes):
                return
            items = refs.wiki_by_imdb_id.get(tid, [])
            if info['source'] == 'matched' and items:
                # The full mirror and an independent fresh search must already
                # agree with the existing binding. Never override an unrelated ID.
                ref = game_reference(items[0]) if len(items) == 1 else None
                referenced = mirror.games.get(ref.get('id') or slugs.get(ref.get('slug'))) if ref else None
                if not referenced or not _related_release(title, mirror.games[int(native)], referenced, items[0]):
                    return
                siblings = {snak_value(r.get('mainsnak')) for r in best_claims(items[0], 'P345')} - {tid}
                if any(refs.imdb_by_id[other].get('year') in (None, title['year'])
                       for other in siblings if other in refs.imdb_by_id):
                    return
                info['evidence']['matching']['related_release'] = {
                    'item': items[0]['id'], 'igdb_id': referenced['id'], 'years': sorted(years(referenced))}
                info['evidence']['dependencies'].append(f"igdb:{referenced['id']}")
            await _check_generations(db, refs)
            evidence = info['evidence']
            if info['source'] == 'matched':
                evidence['matching']['support'].update(candidate_key=key,
                    candidate_fingerprint=data['scope_fingerprint'], candidate_observations=data['scope_observations'])
                evidence['dependencies'].append(f'igdb-query:{key}')
            old.source, old.evidence = info['source'], evidence
            await revision(db)
            stats['revalidated'] += 1
        coverage = dict(job.coverage)
        if not active:
            from core.game_principal_queue import enqueue
            await enqueue(db, [wid])
            for key in ('principal_generation', 'principal_title', 'principal_fingerprint'):
                coverage.pop(key, None)
        for key in ('mapping_revalidation', 'retry_mode', 'same_failure_count'):
            coverage.pop(key, None)
        job.coverage = {**coverage, 'state': 'mapped', 'mapping_complete': True, 'detail_pending': True}
        job.payload = {'state': 'mapped', 'complete': True, 'title_id': tid}
        job.error_code, job.attempts = None, 0
        job.fetched_at = now()
        job.expires_at = job.fetched_at + timedelta(days=30)
        await db.commit()
        stats['repaired_jobs'] += 1

async def _reviewed_candidates(db, refs):
    """Only skip reviewed pairs for the same work revision and complete reference sets."""
    if not refs.wiki_is_complete or not refs.imdb_generation or not refs.wiki_generation:
        return set()
    job = MetadataSnapshot
    coverage = job.coverage
    rows = await db.execute(select(job.entity_id, coverage['reviewed_igdb_id'].astext,
        coverage['reviewed_candidates'], job.payload['local_miss']['local_revision'].astext,
        CatalogueEntity.updated_at).join(CatalogueEntity, CatalogueEntity.id == job.entity_id).where(
            job.provider == 'imdb', job.kind == JOB, job.expires_at > now(),
            job.error_code.is_(None), job.lease_token.is_(None), job.next_attempt_at.is_(None),
            coverage['state'].astext == 'unmapped', coverage['reviewed_candidates'].is_not(None),
            coverage['dataset_generation'].astext == refs.imdb_generation,
            coverage['wiki_generation'].astext == refs.wiki_generation,
            coverage['mapping_revalidation'].astext.is_(None)))
    return {(wid, native, title) for wid, native, titles, revision, updated in rows
            if updated and updated.isoformat() == revision and isinstance(titles, list)
            for title in titles if isinstance(title, str)}

async def _primary_exclusions(db, mirror, entries):
    """Participation can survive even when a game has no independent detail page."""
    from core.game_imdb_coverage import detail_games
    eligible = set(await db.scalars(detail_games().with_only_columns(CatalogueEntity.id)))
    reasons = {}
    supported = set()
    for gid, (wid, attrs, *_) in entries.items():
        native = attrs.get('igdb_id')
        if native and str(native) != str(gid):
            continue
        raw = mirror.games.get(gid, {})
        if mobile_only(raw) or mobile_only(attrs):
            reasons[wid] = 'mobile_only'
        elif erotic_game(raw) or attrs.get('adult') is True:
            reasons[wid] = 'adult'
        elif igdb_game_class(raw) == 'port' and variant_parent(raw):
            reasons[wid] = 'no_independent_detail'
        elif wid not in eligible and attrs.get('game_class') not in (None, 'unknown'):
            reasons[wid] = 'no_independent_detail'
        else:
            supported.add(wid)
    return {wid: why for wid, why in reasons.items() if wid not in supported}

async def _retire_non_detail_jobs(sessions, reasons):
    """Close idle primary checks only. Keep identities, credits and review history."""
    from sqlalchemy import update
    if not reasons:
        return 0
    count = 0
    stamp = now()
    for reason in sorted(set(reasons.values())):
        ids = [wid for wid, value in reasons.items() if value == reason]
        for offset in range(0, len(ids), 500):
            async with sessions() as db:
                await catalogue.write_lock(db)
                jobs = select(MetadataSnapshot.id).where(
                    MetadataSnapshot.provider == 'imdb', MetadataSnapshot.kind == JOB,
                    MetadataSnapshot.entity_id.in_(ids[offset:offset+500]),
                    MetadataSnapshot.coverage['state'].astext.in_(('unresolved', 'conflict')),
                    MetadataSnapshot.lease_token.is_(None), MetadataSnapshot.next_attempt_at.is_(None),
                    MetadataSnapshot.coverage['mapping_revalidation'].astext.is_(None),
                    MetadataSnapshot.error_code.is_(None),
                    ~select(CatalogueIdentity.id).where(
                        CatalogueIdentity.entity_id == MetadataSnapshot.entity_id,
                        CatalogueIdentity.namespace == 'imdb.title',
                        (CatalogueIdentity.source == 'reviewed')
                        | CatalogueIdentity.evidence['mapping_state'].astext.is_distinct_from('quarantined')
                    ).exists()).with_for_update(skip_locked=True)
                result = await db.execute(update(MetadataSnapshot).where(MetadataSnapshot.id.in_(jobs)).values(
                    coverage=MetadataSnapshot.coverage.op('||')({'state': 'excluded', 'reason': reason,
                        'complete': False, 'retry_mode': 'on_demand'}),
                    payload={'state': 'excluded', 'reason': reason, 'complete': False},
                    fetched_at=stamp, expires_at=stamp + timedelta(days=7)
                ).execution_options(synchronize_session=False))
                await db.commit()
                count += result.rowcount
    return count

