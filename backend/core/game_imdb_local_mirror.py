"""Fast evidence-backed IGDB-to-IMDb mapping against a complete local IGDB mirror."""
import asyncio
import json
import logging
import re
import sqlite3
import uuid
from collections import Counter
from datetime import timedelta, timezone
from pathlib import Path

from sqlalchemy import func, select, text
from sqlalchemy.dialects.postgresql import insert

from core import catalogue
from core.config import settings
from core.enrichment_retry import content_recheck, requested_coverage
from core.game_content import erotic_game
from core.game_credit_parents import (
    KIND as PARENT_KIND,
    VERSION as PARENT_VERSION,
    automatic_parent_valid,
    parent_proposal,
    variant_parent,
)
from core.game_imdb_bindings import BINDING_REVISION, context, validate_support, verified_bindings, shared_editions
from core.game_imdb_discovery_source import game_reference, project_game
from core.game_imdb_enrichment import CREDIT_OBSERVATION, JOB, now
from core.game_imdb_mapping import game_mapping
from core.game_imdb_snapshot import title_header
from core.game_mapping_policy import corroboration_useful
from core.game_title_candidates import IDENTITY_FIELDS, candidate_scope
from core.game_source_cache import GameSourceCache
from core.game_title_match import (
    VERSION as MATCHER_VERSION,
    decide,
    spelling,
    title_formats,
    valid_binding_evidence,
    years,
)
from core.game_types import CREDIT_CHILDREN, capabilities, igdb_game_class, mobile_only
from core.game_version_scope import VERSION as SCOPE_VERSION, predates_version
from core.game_work import Priority, job_key
from core.wikidata_claims import best_claims, qualified, snak_value
from models.catalogue import CatalogueEntity, CatalogueIdentity, MetadataSnapshot
from models.game_mapping import GameMappingGeneration, GameMappingReference
from models.game_runner import GameWorkDemand

log = logging.getLogger(__name__)

COMPACT_FIELDS = (
    'id', 'name', 'slug', 'alternative_names', 'first_release_date', 'release_dates',
    'game_type', 'version_parent', 'parent_game', 'websites', 'external_games',
    'involved_companies', 'platforms', 'ports', 'genres', 'cover', 'remakes', 'remasters', 'expanded_games', 'themes',
)
ANNUAL_RE = re.compile(r'(.+?)\s+(?:\(([0-9]{4})\)|([0-9]{4}))\Z')
EPISODE_RE = re.compile(r'^(.*?)(?::\s*|\s+[-–—]\s+)(episode\s+(?:[0-9]+|[a-z]+))\s*\Z', re.IGNORECASE)


def _compact_igdb(raw: dict) -> dict:
    game = {field: raw[field] for field in COMPACT_FIELDS if field in raw}
    # Launch filenames are not aliases. One Game.exe label alone collides with
    # thousands of unrelated games. Never filter the actual primary title.
    labels = [row for key in ('alternative_names', 'game_localizations')
              for row in raw.get(key) or [] if isinstance(row, dict)
              and isinstance(row.get('name'), str) and row['name'].strip()
              and not row['name'].strip().casefold().endswith('.exe')]
    if labels or 'alternative_names' in game:
        game['alternative_names'] = labels
    return game


def _reference_aliases(title, aliases, akas):
    # These are labels of the same release, not working titles, subtitles,
    # episodes, bootlegs, reissues or abbreviations. Keep the provider data intact.
    labels = list(aliases) if isinstance(aliases, list) else []
    for row in akas or []:
        if not isinstance(row, dict) or row.get('types') != r'\N':
            continue
        attr, label = row.get('attributes'), row.get('title')
        # Literal translations and unspecified regional labels are useful for
        # romanized titles. Exclude short names and generic single words.
        if (attr in {'complete title', 'long title', 'game box title', 'alternative spelling',
                     'alternative transliteration', 'transliterated title'}
                or (attr in {r'\N', 'literal title', 'literal English title'}
                    and len(spelling(label)) >= 10 and ' ' in spelling(label))):
            labels.append(label)
    return list(dict.fromkeys(name for name in labels if isinstance(name, str) and name.strip() and name != title))


def _igdb_names(raw: dict) -> list[str]:
    names = []
    if isinstance(raw.get('name'), str) and raw['name'].strip():
        names.append(raw['name'])
    for alt in raw.get('alternative_names') or []:
        if isinstance(alt, dict) and isinstance(alt.get('name'), str) and alt['name'].strip():
            names.append(alt['name'])
    return names


def _is_sport(raw: dict) -> bool:
    return any(isinstance(g, dict) and g.get('name') == 'Sport' for g in raw.get('genres') or [])


def _spacing_key(name):
    words = spelling(name).split()
    if len(words) >= 3 and sum(len(word) for word in words if word.isalpha()) >= 14:
        return ''.join(words)
    return None


def _single_compound(one, two):
    """Allow one split/join in a long title with at least two unchanged words."""
    left, right = spelling(one).split(), spelling(two).split()
    if len(left) > len(right):
        left, right = right, left
    if len(left) < 3 or len(right) <= len(left):
        return False
    width = len(right) - len(left) + 1
    return any(word.isalpha() and left[:i] == right[:i] and left[i+1:] == right[i+width:]
               and word == ''.join(right[i:i+width]) for i, word in enumerate(left))


class LocalIGDBMirror:
    """In-memory indexed view of a complete local IGDB capture SQLite database."""

    def __init__(self, sqlite_path: str | Path):
        self.path = Path(sqlite_path)
        self.games: dict[int, dict] = {}
        self.by_spelling: dict[str, set[int]] = {}
        self.by_format: dict[str, set[int]] = {}
        self.by_spacing: dict[str, list[int]] = {}
        self.by_parent_spelling: dict[str, set[int]] = {}
        self.by_parent_format: dict[str, set[int]] = {}
        self.sports_by_base_format: dict[str, set[int]] = {}

    def load(self) -> int:
        uri = self.path.resolve().as_uri() + '?mode=ro'
        conn = sqlite3.connect(uri, uri=True, timeout=5)
        try:
            for gid, facts_str in conn.execute('SELECT id, facts FROM games'):
                raw = _compact_igdb(json.loads(facts_str))
                self.games[gid] = raw
                if key := _spacing_key(raw.get('name')):
                    self.by_spacing.setdefault(key, []).append(gid)
                for name in _igdb_names(raw):
                    sp = spelling(name)
                    if sp:
                        self.by_spelling.setdefault(sp, set()).add(gid)
                    for fmt in title_formats(name):
                        self.by_format.setdefault(fmt, set()).add(gid)
                kind = igdb_game_class(raw)
                if kind in CREDIT_CHILDREN:
                    parent = raw.get('parent_game')
                    if isinstance(parent, dict) and isinstance(parent.get('name'), str):
                        psp = spelling(parent['name'])
                        if psp:
                            self.by_parent_spelling.setdefault(psp, set()).add(gid)
                        if kind == 'episode':
                            for fmt in title_formats(parent['name']):
                                self.by_parent_format.setdefault(fmt, set()).add(gid)
                if kind == 'game' and not raw.get('parent_game') and not raw.get('version_parent') and _is_sport(raw):
                    m = ANNUAL_RE.fullmatch(raw.get('name', ''))
                    if m:
                        for fmt in title_formats(m[1]):
                            self.sports_by_base_format.setdefault(fmt, set()).add(gid)
        finally:
            conn.close()
        return len(self.games)

    def candidates_for_title(self, imdb_title: dict) -> list[dict]:
        names = [imdb_title.get('title', ''), *(imdb_title.get('aliases') or [])]
        ids: set[int] = set()
        for name in names:
            if not isinstance(name, str) or not name.strip():
                continue
            sp = spelling(name)
            if sp and sp in self.by_spelling:
                ids.update(self.by_spelling[sp])
            for fmt in title_formats(name):
                if fmt in self.by_format:
                    ids.update(self.by_format[fmt])
                if fmt in self.sports_by_base_format:
                    ids.update(self.sports_by_base_format[fmt])
        primary = imdb_title.get('title', '')
        if isinstance(primary, str):
            if ':' in primary:
                psp = spelling(primary.split(':', 1)[0])
                if psp in self.by_parent_spelling:
                    ids.update(self.by_parent_spelling[psp])
            ep = EPISODE_RE.fullmatch(primary)
            if ep:
                for fmt in title_formats(ep[1]):
                    if fmt in self.by_parent_format:
                        ids.update(self.by_parent_format[fmt])
        return [self.games[gid] for gid in sorted(ids)]


class LocalReferenceIndex:
    """In-memory index of active PostgreSQL IMDb and Wikidata reference generations."""

    def __init__(self):
        self.imdb_generation: str | None = None
        self.imdb_observed_at: str | None = None
        self.imdb_by_id: dict[str, dict] = {}
        self.imdb_by_spelling: dict[str, list[str]] = {}
        self.imdb_by_format: dict[str, list[str]] = {}
        self.imdb_by_colon_prefix: dict[str, list[str]] = {}
        self.imdb_by_ep_prefix_format: dict[str, list[str]] = {}

        self.wiki_generation: str | None = None
        self.wiki_observed_at: str | None = None
        self.wiki_is_complete: bool = False
        self.wiki_by_igdb_id: dict[int, list[dict]] = {}
        self.wiki_by_slug: dict[str, list[dict]] = {}
        self.wiki_by_imdb_id: dict[str, list[dict]] = {}

    async def load(self, sessions) -> dict:
        stamp = now()
        async with sessions() as db:
            imdb_gen = (
                await db.execute(
                    select(GameMappingGeneration.id, GameMappingGeneration.observed_at).where(
                        GameMappingGeneration.source == 'imdb',
                        GameMappingGeneration.active.is_(True),
                        GameMappingGeneration.observed_at >= stamp - timedelta(days=2),
                    )
                )
            ).one_or_none()
            if not imdb_gen:
                raise RuntimeError('No fresh active IMDb mapping generation found (observed within 2 days)')
            self.imdb_generation = imdb_gen.id
            self.imdb_observed_at = imdb_gen.observed_at.isoformat()

            stream = await db.stream(
                select(
                    GameMappingReference.native,
                    GameMappingReference.title,
                    GameMappingReference.year,
                    GameMappingReference.names,
                    GameMappingReference.data['value']['aliases'].label('aliases'),
                    GameMappingReference.data['value']['akas'].label('akas'),
                ).where(
                    GameMappingReference.generation == imdb_gen.id,
                    GameMappingReference.native.startswith('tt'),
                )
            )
            async for batch in stream.partitions(5000):
                for native, title, year, names, aliases, akas in batch:
                    alias_list = _reference_aliases(title, aliases, akas)
                    val = {'id': native, 'title': title, 'year': year, 'aliases': alias_list}
                    self.imdb_by_id[native] = val
                    for sp in set(names or []) | {spelling(name) for name in alias_list}:
                        self.imdb_by_spelling.setdefault(sp, []).append(native)
                    seen_fmt = set()
                    for label in (title, *alias_list):
                        if not isinstance(label, str) or not label.strip():
                            continue
                        for fmt in title_formats(label):
                            if fmt not in seen_fmt:
                                seen_fmt.add(fmt)
                                self.imdb_by_format.setdefault(fmt, []).append(native)
                    if isinstance(title, str):
                        if ':' in title:
                            psp = spelling(title.split(':', 1)[0])
                            if psp:
                                self.imdb_by_colon_prefix.setdefault(psp, []).append(native)
                        ep = EPISODE_RE.fullmatch(title)
                        if ep:
                            for fmt in title_formats(ep[1]):
                                self.imdb_by_ep_prefix_format.setdefault(fmt, []).append(native)

            wiki_gen = (
                await db.execute(
                    select(
                        GameMappingGeneration.id,
                        GameMappingGeneration.observed_at,
                        GameMappingGeneration.coverage,
                    ).where(
                        GameMappingGeneration.source == 'wikidata',
                        GameMappingGeneration.active.is_(True),
                    )
                )
            ).one_or_none()
            if wiki_gen:
                self.wiki_generation = wiki_gen.id
                self.wiki_observed_at = wiki_gen.observed_at.isoformat()
                scope = (wiki_gen.coverage or {}).get('scope')
                self.wiki_is_complete = bool(
                    scope in ('complete_wikidata_dump', 'complete_wikidata_game_links')
                    and wiki_gen.observed_at >= stamp - timedelta(days=7)
                )
                wstream = await db.stream(
                    select(
                        GameMappingReference.igdb_ids,
                        GameMappingReference.imdb_ids,
                        GameMappingReference.data['value'].label('value'),
                    ).where(GameMappingReference.generation == wiki_gen.id)
                )
                async for batch in wstream.partitions(2000):
                    for igdb_ids, imdb_ids, value in batch:
                        if not isinstance(value, dict):
                            continue
                        for gid in igdb_ids or []:
                            self.wiki_by_igdb_id.setdefault(int(gid), []).append(value)
                        for tid in imdb_ids or []:
                            if isinstance(tid, str) and tid:
                                self.wiki_by_imdb_id.setdefault(tid, []).append(value)
                        for row in best_claims(value, 'P5794'):
                            slug = snak_value(row.get('mainsnak'))
                            if isinstance(slug, str) and slug:
                                self.wiki_by_slug.setdefault(slug, []).append(value)

        return {
            'imdb_generation': self.imdb_generation,
            'imdb_titles': len(self.imdb_by_id),
            'wiki_generation': self.wiki_generation,
            'wiki_is_complete': self.wiki_is_complete,
            'wiki_igdb_ids': len(self.wiki_by_igdb_id),
            'wiki_slugs': len(self.wiki_by_slug),
        }

    def candidate_imdb_ids(self, raw: dict) -> list[str]:
        hits: set[str] = set()
        for name in _igdb_names(raw):
            sp = spelling(name)
            if sp and sp in self.imdb_by_spelling:
                hits.update(self.imdb_by_spelling[sp])
            for fmt in title_formats(name):
                if fmt in self.imdb_by_format:
                    hits.update(self.imdb_by_format[fmt])
        kind = igdb_game_class(raw)
        if kind in CREDIT_CHILDREN:
            parent = raw.get('parent_game')
            if isinstance(parent, dict) and isinstance(parent.get('name'), str):
                psp = spelling(parent['name'])
                if psp in self.imdb_by_colon_prefix:
                    hits.update(self.imdb_by_colon_prefix[psp])
                if kind == 'episode':
                    for fmt in title_formats(parent['name']):
                        if fmt in self.imdb_by_ep_prefix_format:
                            hits.update(self.imdb_by_ep_prefix_format[fmt])
        if kind == 'game' and not raw.get('parent_game') and not raw.get('version_parent') and _is_sport(raw):
            m = ANNUAL_RE.fullmatch(raw.get('name', ''))
            if m:
                for fmt in title_formats(m[1]):
                    if fmt in self.imdb_by_format:
                        hits.update(self.imdb_by_format[fmt])
        return sorted(hits)

    def wikidata_for_game(self, igdb_id: int, slug: str | None) -> list[dict]:
        seen = {}
        for item in self.wiki_by_igdb_id.get(igdb_id, ()):
            seen[item['id']] = item
        if slug:
            for item in self.wiki_by_slug.get(slug, ()):
                seen[item['id']] = item
        return list(seen.values())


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
