# ruff: noqa: F401,F403,F405,F722,F811
from ._shared import *
from .datasets_index import LocalIGDBMirror, LocalReferenceIndex

def _build_evidence(source: str, title_id: str, native: str, base_evidence: dict) -> dict:
    dependencies = [f'imdb:{title_id}', f'igdb:{native}']
    if item := (base_evidence.get('wikidata') or {}).get('wikidata_id'):
        dependencies.append(f'wikidata:{item}')
    proof = base_evidence.get('matching') or {}
    for name in [(proof.get('imdb') or {}).get('title'), *(proof.get('imdb') or {}).get('aliases', [])]:
        if spelling(name):
            dependencies.extend([f'imdb-name:{spelling(name)}', f'igdb-name:{spelling(name)}'])
    dependencies.extend(proof.get('dependencies', []))
    return {
        **base_evidence,
        'mapping_state': 'active',
        'matcher_version': MATCHER_VERSION,
        'version_scope_policy': SCOPE_VERSION,
        'evidence_revision': uuid.uuid4().hex,
        'dependencies': sorted(set([*dependencies, *base_evidence.get('dependencies', [])])),
    }

def _evaluate_game(
    work_id: int,
    native: str,
    slug: str | None,
    attrs: dict,
    updated_at,
    created_at,
    valid_child_parent: bool,
    mirror: LocalIGDBMirror,
    refs: LocalReferenceIndex,
) -> tuple[str, dict]:
    """Pure CPU evaluation of one unbound game against complete local mirror & references."""
    if not (capabilities(attrs).searchable or valid_child_parent):
        if not mobile_only(attrs) and attrs.get('game_class', 'unknown') in CREDIT_CHILDREN | {'unknown'}:
            return 'skip_retry', {}
        return 'excluded', {}

    igdb_int = int(native)
    wiki_status = 'unmapped'
    wiki_mappings = []
    if refs.wiki_is_complete:
        wiki_items = refs.wikidata_for_game(igdb_int, slug)
        if wiki_items:
            mappings = [game_mapping(raw, native, slug) for raw in wiki_items]
            canonical = {raw['id'] for raw in wiki_items}
            titles = {row['imdb_id'] for row in mappings if row['status'] == 'verified'}
            if len(canonical) != 1 or any(row['status'] == 'conflict' for row in mappings) or len(titles) > 1:
                wiki_status = 'conflict'
                wiki_mappings = mappings
            elif not titles:
                wiki_status = 'unmapped'
                wiki_mappings = mappings
            elif any(row['status'] != 'verified' for row in mappings):
                wiki_status = 'conflict'
                wiki_mappings = mappings
            else:
                mapped = mappings[0]
                title_id = mapped['imdb_id']
                imdb_rec = refs.imdb_by_id.get(title_id)
                if not imdb_rec:
                    return 'needs_live', {'reason': 'wikidata_title_outside_dataset'}
                header = title_header(imdb_rec)
                if predates_version(header, attrs):
                    return 'needs_live', {'reason': 'predates_version'}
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
                return 'bind', {'source': 'wikidata', 'title_id': title_id, 'evidence': evidence}

    # Reverse lookup via local IGDB mirror + local IMDb generation
    raw = mirror.games.get(igdb_int)
    if raw is None:
        return 'needs_live', {'reason': 'missing_from_igdb_mirror'}

    candidate_ids = refs.candidate_imdb_ids(raw)
    if len(candidate_ids) >= 101:
        return 'unresolved', {'reason': 'incomplete_candidates'}

    raw_names = _igdb_names(raw)
    local_revision = updated_at.isoformat()

    if not candidate_ids:
        if wiki_status == 'conflict':
            return 'conflict', {}
        if not refs.wiki_is_complete:
            return 'needs_live', {'reason': 'wiki_not_complete'}
        miss = {
            'dataset_generation': refs.imdb_generation,
            'local_revision': local_revision,
            'names': sorted({spelling(n) for n in raw_names if spelling(n)}),
        }
        return 'unmapped', {'checked_no_connection': True, 'local_miss': miss, 'native': native}

    accepted = []
    possible = []
    uncertain = False
    for tid in candidate_ids:
        t_val = refs.imdb_by_id[tid]
        decision = decide(
            t_val,
            [raw],
            complete=True,
            branches=[{'kind': 'local_imdb_index', 'generation': refs.imdb_generation, 'complete': True}],
        )
        if decision['status'] == 'verified':
            accepted.append((t_val, decision))
        elif decision['evidence']['candidates']:
            possible.append((t_val, decision))
            if t_val.get('year') is None or not decision['evidence']['candidates'][0]['years']:
                uncertain = True

    if not accepted and len(possible) == 1:
        accepted = possible
        uncertain = False

    if len(accepted) != 1 or uncertain:
        checked_no_connection = refs.wiki_is_complete and wiki_status == 'unmapped' and not accepted and not possible
        miss = None
        if checked_no_connection:
            miss = {
                'dataset_generation': refs.imdb_generation,
                'local_revision': local_revision,
                'names': sorted({spelling(n) for n in raw_names if spelling(n)}),
            }
        state = 'unresolved' if (accepted or uncertain) else ('conflict' if wiki_status == 'conflict' else 'unmapped')
        return state, {'checked_no_connection': checked_no_connection, 'local_miss': miss, 'native': native}

    t_val, _ = accepted[0]
    title_id = t_val['id']

    for mapping in wiki_mappings:
        claims = {snak_value(row.get('mainsnak')) for row in mapping.get('evidence', {}).get('P345', [])} - {None}
        if claims and claims != {title_id}:
            return ('conflict' if wiki_status == 'conflict' else 'unresolved'), {}

    header = title_header(t_val)
    current_title = {
        **t_val,
        'id': title_id,
        'title': header['titleText']['text'],
        'year': (header.get('releaseYear') or {}).get('year'),
    }
    igdb_candidates = mirror.candidates_for_title(current_title)
    proof = decide(
        current_title,
        igdb_candidates,
        complete=True,
        branches=[{'kind': 'local_igdb_mirror', 'complete': True}],
    )
    if proof['status'] == 'unresolved' and corroboration_useful(proof):
        return 'needs_live', {'reason': 'corroboration_useful', 'title_id': title_id}
    if proof['status'] != 'verified' or str(proof['igdb_id']) != native:
        return 'unresolved', {'reason': 'changed_imdb_identity'}

    if wiki_status == 'conflict':
        scope = {igdb_int, *[row['id'] for row in proof['evidence'].get('rename_scope', [])]}
        slugs = {row.get('slug') for row in igdb_candidates if row['id'] in scope} - {None}
        if not wiki_mappings:
            return 'conflict', {}
        for mapping in wiki_mappings:
            ev = mapping.get('evidence', {})
            ids = [snak_value(row.get('mainsnak')) for row in ev.get('P9043', [])]
            ids.extend(value for row in ev.get('P5794', []) for value in qualified(row, 'P9043'))
            names_p = [snak_value(row.get('mainsnak')) for row in ev.get('P5794', [])]
            if not ids and not names_p:
                return 'conflict', {}
            if any(not isinstance(value, str) or not value.isdigit() or int(value) not in scope for value in ids):
                return 'conflict', {}
            if not ids and any(value not in slugs for value in names_p):
                return 'conflict', {}

    games_map = {row['id']: row for row in igdb_candidates}
    parent = raw.get('parent_game')
    if igdb_game_class(raw) in CREDIT_CHILDREN and isinstance(parent, dict) and parent.get('id') not in games_map:
        parent_raw = mirror.games.get(parent['id'])
        if parent_raw:
            games_map[parent['id']] = parent_raw
    projected = project_game(title_id, raw, games_map, proof['evidence'])
    if projected['status'] != 'verified':
        return projected['status'], {'reason': projected.get('reason')}

    scope_names = sorted({spelling(n) for n in [current_title['title'], *current_title.get('aliases', [])] if spelling(n)})
    proof['evidence'].update(
        direction='igdb_to_imdb',
        support={
            'check_wikidata_generation': True,
            'wikidata_generation': refs.wiki_generation,
            'wiki_snapshots': [],
            'imdb_generation': refs.imdb_generation,
            'snapshots': [],
        },
        dependencies=[
            f'wikidata-imdb:{title_id}',
            *[f'igdb-name:{name}' for name in scope_names],
            *[
                f'wikidata:{m["evidence"]["wikidata_id"]}'
                for m in wiki_mappings
                if m.get('evidence', {}).get('wikidata_id')
            ],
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
    return 'bind', {'source': 'matched', 'title_id': title_id, 'evidence': evidence}

async def _flush_bindings(sessions, batch: list[tuple[int, str, str, dict]], stats: Counter):
    if not batch:
        return
    stamp = now()
    expires = stamp + timedelta(days=30)
    work_ids = [w for w, _, _, _ in batch]
    title_ids = [t for _, _, t, _ in batch]
    async with sessions() as db:
        await catalogue.write_lock(db)
        existing_works = set(
            await db.scalars(
                select(CatalogueIdentity.entity_id).where(
                    CatalogueIdentity.namespace == 'imdb.title',
                    CatalogueIdentity.entity_id.in_(work_ids),
                )
            )
        )
        existing_titles = set(
            await db.scalars(
                select(CatalogueIdentity.external_id).where(
                    CatalogueIdentity.namespace == 'imdb.title',
                    CatalogueIdentity.external_id.in_(title_ids),
                )
            )
        )
        existing_titles.update(await db.scalars(select(MetadataSnapshot.external_id).where(
            MetadataSnapshot.provider == 'imdb', MetadataSnapshot.kind.in_((PARENT_KIND, 'game_credit_alias')),
            MetadataSnapshot.external_id.in_(title_ids))))
        roots = set((await db.execute(select(CatalogueIdentity.entity_id, CatalogueIdentity.external_id)
            .where(CatalogueIdentity.entity_id.in_(work_ids), CatalogueIdentity.namespace == 'igdb.game'))).all())
        protected = set(await db.scalars(select(MetadataSnapshot.entity_id).where(
            MetadataSnapshot.provider == 'imdb', MetadataSnapshot.kind == JOB,
            MetadataSnapshot.entity_id.in_(work_ids), (MetadataSnapshot.lease_token.is_not(None)
                | MetadataSnapshot.coverage['mapping_revalidation'].astext.is_not(None)
                | (MetadataSnapshot.coverage['state'].astext == 'conflict')
                | (MetadataSnapshot.error_code == 'identity_conflict')))))
        ident_rows = []
        snap_rows = []
        seen_works = set(existing_works)
        seen_titles = set(existing_titles)
        for work_id, source, title_id, evidence in batch:
            if (work_id, evidence['igdb_id']) not in roots or work_id in protected:
                stats['skipped_changed'] += 1
                continue
            if work_id in seen_works:
                stats['skipped_already_bound'] += 1
                continue
            if title_id in seen_titles:
                stats['title_collision'] += 1
                snap_rows.append({
                    'provider': 'imdb',
                    'kind': JOB,
                    'external_id': str(work_id),
                    'entity_id': work_id,
                    'payload': {'state': 'conflict', 'complete': False},
                    'coverage': {'state': 'conflict', 'complete': False, 'retry_mode': 'on_demand'},
                    'lease_token': None,
                    'lease_until': None,
                    'next_attempt_at': None,
                    'error_code': 'identity_conflict',
                    'attempts': 0,
                    'fetched_at': stamp,
                    'expires_at': stamp + timedelta(days=30),
                })
                continue
            seen_works.add(work_id)
            seen_titles.add(title_id)
            ident_rows.append({
                'entity_id': work_id,
                'namespace': 'imdb.title',
                'external_id': title_id,
                'source': source,
                'evidence': evidence,
                'created_at': stamp,
            })
            snap_rows.append({
                'provider': 'imdb',
                'kind': JOB,
                'external_id': str(work_id),
                'entity_id': work_id,
                'payload': {'state': 'mapped', 'complete': True, 'title_id': title_id},
                'coverage': {'state': 'mapped', 'mapping_complete': True, 'detail_pending': True},
                'lease_token': None,
                'lease_until': None,
                'next_attempt_at': None,
                'error_code': None,
                'attempts': 0,
                'fetched_at': stamp,
                'expires_at': expires,
            })
            stats[f'bound_{source}'] += 1
        if ident_rows:
            from core.game_principal_queue import enqueue
            inserted = await db.scalars(insert(CatalogueIdentity).values(ident_rows)
                .on_conflict_do_nothing().returning(CatalogueIdentity.entity_id))
            await enqueue(db, inserted)
            version = {'revision': uuid.uuid4().hex}
            await db.execute(
                insert(MetadataSnapshot)
                .values(
                    provider='imdb',
                    kind=BINDING_REVISION,
                    external_id='current',
                    coverage=version,
                    fetched_at=stamp,
                )
                .on_conflict_do_update(
                    constraint='uq_catalogue_snapshot',
                    set_={'coverage': version, 'fetched_at': stamp},
                )
            )
        if snap_rows:
            stmt = insert(MetadataSnapshot).values(snap_rows)
            await db.execute(
                stmt.on_conflict_do_update(
                    constraint='uq_catalogue_snapshot',
                    set_={
                        'payload': stmt.excluded.payload,
                        'coverage': stmt.excluded.coverage,
                        'lease_token': None,
                        'lease_until': None,
                        'next_attempt_at': None,
                        'error_code': stmt.excluded.error_code,
                        'attempts': 0,
                        'fetched_at': stamp,
                        'expires_at': stmt.excluded.expires_at,
                    },
                    where=MetadataSnapshot.lease_token.is_(None)
                          & MetadataSnapshot.coverage['mapping_revalidation'].astext.is_(None),
                )
            )
        await db.commit()

