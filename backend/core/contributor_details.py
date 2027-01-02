"""Complete known credits plus cached provider discovery, without importing on reads."""

import asyncio
import json
import logging
import re
from collections import defaultdict
from datetime import date
from time import time
from types import SimpleNamespace
from urllib.parse import urlsplit

from httpx import HTTPStatusError
from sqlalchemy import BigInteger, String, case, cast, exists, func, literal, or_, select, tuple_, union_all
from sqlalchemy.dialects.postgresql import aggregate_order_by
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import aliased, load_only
from sqlalchemy.ext.asyncio import async_sessionmaker

from core import contributor_career, contributor_read_model, person_portrait, settings_store, tmdb
from core.browse import GENRES, anime_visible
from core.contributor_screen_window import read_timeline_editor, read_window
from core.media_images import IMAGE_POLICY_VERSION, screen_backdrop
from core.countries import country_codes
from core.catalog_search import category_exclusion, result_filter_values, result_filters, matches_result_filters
from core.statistics_genres import poster
from core.statistics_staff import ACTING, role_label, role_order
from core.credit_roles import work_credit
from core.contributor_roles import PERSON_ROLES, game_primary_profession, preferred_role, primary_profession
from core.result_categories import AWARDS_SHOW, EXCLUDABLE_CATEGORIES
from core.tracking_editor import apply_editor_context, attach_contributor_editor_context
from core.studio_groups import (studio_root, studio_root_expression, studio_members, studio_companies,
                               studio_display_name, studio_entity_ids)
from models import Media
from models.base import MediaType
from models.catalogue import CatalogueEntity, CatalogueIdentity, CatalogueLegacyLink, ContributorSearch, MetadataSnapshot
from models.title_credits import TitleCredits
from models.tracking import TrackedEntry

PAGE_SIZE = 24


class ContributorCold(Exception):
    """The requested view needs preparation before it can be rendered."""


SAVED_INFORMATION = 'Online metadata is temporarily unavailable. Showing saved information.'
STUDIO_DISCOVERY_BUDGET = 8
STUDIO_PAGE_TTL = 24 * 60 * 60
_studio_refreshes = {}
_UNSET = object()
log = logging.getLogger(__name__)
WORK_MEDIA = (Media.id, Media.title, Media.media_type, Media.tmdb_id, Media.tvdb_id, Media.imdb_id, Media.adult,
              Media.release_date, Media.poster_path, Media.backdrop_path, Media.runtime, Media.tmdb_data)
_public_page_flights = {}


def positive_id(value):
    return int(value) if str(value).isdecimal() and 0 < int(value) <= 2147483647 else None


def public_url(value):
    if not isinstance(value, str):
        return None
    try:
        url = urlsplit(value)
        return value if url.scheme in ("http", "https") and url.hostname and not url.username and not url.password else None
    except ValueError:
        return None


def is_actor(credit):
    return credit.role == 'actor' or role_label(credit).casefold() in ACTING


def accepted_role(kind, acting):
    return kind in ("person", "studio") or acting == (kind == "actor")


def merge_work_metadata(preferred, fallback):
    metadata = {**fallback, **preferred}
    for field in ('genres', 'genre_ids'):
        original, alternate = preferred.get(field), fallback.get(field)
        if alternate and alternate != original:
            metadata[field] = [*(original or []), *(genre for genre in alternate if genre not in (original or []))]
    return metadata


def merge_works(rows):
    """Keep movie/series IDs distinct and retain every job and character."""
    merged = {}
    aliases = {}
    for row in rows:
        external = (row["type"], row.get("tmdb_id")) if row.get("tmdb_id") else None
        key = aliases.get(external, row["key"]) if external else row["key"]
        item = merged.setdefault(key, {**row, "roles": [], "characters": []})
        if external:
            aliases[external] = key
        for field in ("roles", "characters"):
            item[field] = sorted(set(item[field]) | set(row.get(field) or []), key=lambda label: (role_order(label), label))
        item["_metadata"] = merge_work_metadata(item.get("_metadata") or {}, row.get("_metadata") or {})
        for field in ("id", "poster", "backdrop", "release_date", "year"):
            if not item.get(field) and row.get(field):
                item[field] = row[field]
    return list(merged.values())


def remote_work(raw, kind, *, acting=None):
    media_type = kind or {"movie": "movie", "tv": "series"}.get(raw.get("media_type"))
    native = positive_id(raw.get("id"))
    title = raw.get("title") or raw.get("name")
    if media_type not in ("movie", "series") or not native or not title or raw.get("adult"):
        return None
    date = raw.get("release_date") or raw.get("first_air_date")
    return {"key": f"{media_type}:{native}", "id": None, "tmdb_id": native, "type": media_type,
            "title": title, "poster": poster(raw.get("poster_path")), "backdrop": poster(raw.get("backdrop_path")),
            "release_date": date, "year": (date or "")[:4], "roles": ["Actor" if acting else raw.get("job") or "Production"] if acting is not None else [],
            "characters": [raw["character"]] if acting and raw.get("character") else [],
            "_metadata": {**raw, "genres": [GENRES.get(id, "") for id in raw.get("genre_ids") or []]}}


async def legacy_screen_works(db, natives, fields, metadata_field):
    """Resolve legacy credits to their saved titles without transferring unrelated credits."""
    credits = TitleCredits
    screen_types = (MediaType.movie, MediaType.series)
    evidence = select(credits.tmdb_id, credits.media_type, *(getattr(credits, field) for field in fields)).where(
        credits.media_type.in_(('movie', 'series')),
        or_(*(getattr(credits, field).contains([{'id': native}]) for field in fields for native in natives)),
    ).cte('legacy_screen_credit')
    matches_credit = (evidence.c.tmdb_id == Media.tmdb_id) & (evidence.c.media_type == Media.media_type.cast(String))
    ids = select(Media.id).join(evidence, matches_credit)
    if metadata_field:
        ids = ids.union(select(Media.id).where(Media.media_type.in_(screen_types),
            or_(*(Media.tmdb_data[metadata_field].contains([{'id': native}]) for native in natives))))
    eligible = ids.subquery()
    return (await db.execute(select(Media, *(evidence.c[field] for field in fields)).options(load_only(*WORK_MEDIA))
        .join(eligible, eligible.c.id == Media.id).outerjoin(evidence, matches_credit))).all()


async def screen_work_links(db, work_ids):
    """Batch current work identities, explicit legacy links and provider-ID matches."""
    identity = CatalogueIdentity
    screen_types = (MediaType.movie, MediaType.series)
    identities = select(identity.entity_id, identity.namespace, identity.external_id, literal(None).label('media_id')).where(
        identity.entity_id.in_(work_ids),
        identity.namespace.in_(('tmdb.movie', 'tmdb.series', 'tvdb.movie', 'tvdb.series')),
    )
    link = CatalogueLegacyLink
    links = select(link.entity_id, literal(None, String), literal(None, String), link.media_id
        ).where(link.entity_id.in_(work_ids))
    sources = union_all(identities, links).subquery()
    rows = (await db.execute(select(sources.c.entity_id, sources.c.namespace, sources.c.external_id, Media).options(
        load_only(*WORK_MEDIA))
        .outerjoin(Media, (Media.id == sources.c.media_id) & Media.media_type.in_(screen_types)))).all()
    by_provider = defaultdict(set)
    linked_works = defaultdict(list)
    for work_id, namespace, external_id, _ in rows:
        if namespace and (native := positive_id(external_id)) and str(native) == external_id:
            provider, kind = namespace.split('.', 1)
            by_provider[provider].add((MediaType(kind), native))
            linked_works[provider, kind, native].append(work_id)
    terms = [tuple_(Media.media_type, getattr(Media, f'{provider}_id')).in_(pairs)
             for provider, pairs in by_provider.items()]
    if terms:
        for media in await db.scalars(select(Media).options(load_only(*WORK_MEDIA)).where(or_(*terms)).order_by(Media.id)):
            for provider in by_provider:
                for work_id in linked_works.get((provider, media.media_type.value, getattr(media, f'{provider}_id')), ()):
                    rows.append((work_id, None, None, media))
    return rows


async def known_works(db, entity, native, kind, viewer, *, canonical_facts=None, captured_media=None,
                      captured_identities=None, captured_links=None):
    rows = []
    credits = []
    media_candidates = defaultdict(list)
    work_identities = defaultdict(dict)
    if entity or (kind == 'studio' and native):
        if canonical_facts is None:
            contributor_ids = (studio_entity_ids(native, entity.id if entity else None) if kind == 'studio'
                               else contributor_read_model.person_member_ids(entity.id))
            canonical_facts = await contributor_read_model.local_credit_facts(db, contributor_ids, studio=kind == 'studio',
                person_id=entity.id if kind != 'studio' else None)
        credits = canonical_facts
        credits = [fact for fact in credits if accepted_role(kind, fact['role'] == 'actor')]
        ids = {fact['id'] for fact in credits}
        if ids:
            for work_id, namespace, external_id, media in await screen_work_links(db, ids):
                if namespace and (native_id := positive_id(external_id)):
                    work_identities[work_id][namespace.split('.', 1)[0]] = native_id
                    if captured_identities is not None:
                        captured_identities.add((namespace, native_id))
                if media:
                    media_candidates[work_id].append(media)
                    if captured_links is not None and namespace is None:
                        captured_links.add(media.id)
    local = []
    if native:
        natives = studio_members(native) if kind == 'studio' else (native,)
        fields = {"studio": ("studios",), "actor": ("cast",), "staff": ("directors", "writers"),
                  "person": ("cast", "directors", "writers")}[kind]
        metadata_field = 'production_companies' if kind == 'studio' else 'created_by' if kind != 'actor' else None
        local = await legacy_screen_works(db, natives, fields, metadata_field)
    # Only a choice between legacy aliases depends on which local ID the viewer tracks.
    aliases = set()
    if viewer or captured_media is not None:
        for candidates in media_candidates.values():
            ids = {media.id for media in candidates}
            if len(ids) > 1:
                aliases.update(ids)
        legacy_ids = defaultdict(set)
        for media, *_ in local:
            if media.tmdb_id:
                legacy_ids[media.media_type, media.tmdb_id].add(media.id)
        for ids in legacy_ids.values():
            if len(ids) > 1:
                aliases.update(ids)
    if captured_media is not None:
        captured_media.update(media.id for candidates in media_candidates.values() for media in candidates)
        captured_media.update(media.id for media, *_ in local)
        if aliases:
            captured_media.add(None)
    own = set(await db.scalars(select(TrackedEntry.media_id).where(
        TrackedEntry.user_id == viewer.id, TrackedEntry.media_id.in_(aliases)))) if viewer and aliases else set()
    for credit in credits:
        work_id = credit['id']
        kind_of_work = credit['kind']
        # Prefer the viewer's actual tracking row over an older metadata alias.
        media = min(media_candidates[work_id], key=lambda m: (m.id not in own, m.id), default=None)
        data = merge_work_metadata(credit['attributes'], (media.tmdb_data or {}) if media else {})
        if media and media.runtime:
            data['runtime'] = media.runtime
        if media and media.adult:
            data['adult'] = True
        ids = work_identities[work_id]
        release = data.get('release_date') or data.get('first_air_date') or (media.release_date if media else None)
        rows.append({'key': f'catalogue:{work_id}', 'id': media.id if media else None,
            'tmdb_id': ids.get('tmdb') or (media.tmdb_id if media else None), 'type': kind_of_work,
            'title': credit['name'], 'poster': poster(credit['image'] or (media.poster_path if media else None)),
            'backdrop': poster(media.backdrop_path if media else data.get('backdrop_path')),
            'release_date': release, 'year': (release or '')[:4],
            'roles': credit['roles'], 'characters': credit['characters'], '_credit_role': credit['role'],
            'href': f"https://www.thetvdb.com/dereferrer/{kind_of_work}/{ids['tvdb']}" if not media and not ids.get('tmdb') and ids.get('tvdb') else None,
            '_metadata': data})
    if local:
        for media, *legacy_credits in sorted(local, key=lambda row: (row[0].id not in own, row[0].id)):
            matches = []
            for field, credits in zip(fields, legacy_credits, strict=True):
                matches += [(p, {"cast": "Actor", "directors": "Director", "writers": "Writer", "studios": "Production"}[field])
                            for p in credits or [] if isinstance(p, dict) and positive_id(p.get("id")) in natives]
            if metadata_field:
                matches += [(p, "Production" if kind == "studio" else "Creator")
                            for p in (media.tmdb_data or {}).get(metadata_field) or []
                            if isinstance(p, dict) and positive_id(p.get("id")) in natives]
            matches = [(p, role) for p, role in matches if kind == 'studio' or work_credit(role, p.get('character'))]
            if not matches:
                continue
            gallery = (media.tmdb_data or {}).get('_anylist_images') or {}
            primary = gallery.get('primary_poster') if gallery.get('version') == IMAGE_POLICY_VERSION else None
            item = {'id': media.id, 'title': media.title, 'type': media.media_type.value, 'tmdb_id': media.tmdb_id,
                    'poster': primary or media.poster_path, 'backdrop': screen_backdrop(media)['backdrop'] or media.backdrop_path,
                    'release_date': media.release_date, 'year': (media.release_date or '')[:4]}
            for credit_role in PERSON_ROLES if kind == "person" else (kind,):
                credits = [(p, role) for p, role in matches if accepted_role(credit_role, role == "Actor")]
                if credits:
                    rows.append({**item, "key": f"{media.media_type.value}:{media.tmdb_id or 'local-' + str(media.id)}",
                        "roles": [role for _, role in credits],
                        "characters": [p["character"] for p, role in credits if role == "Actor" and p.get("character")],
                        "_credit_role": credit_role,
                        "_metadata": {**(media.tmdb_data or {}), "runtime": media.runtime or (media.tmdb_data or {}).get("runtime"),
                                      "adult": media.adult or (media.tmdb_data or {}).get("adult", False)}})
    return rows if kind == "person" else merge_works(rows)


async def attach_list_membership(db, viewer, works):
    """Resolve list status without loading scores, notes or editor state for hidden rows."""
    if not viewer or not works:
        return
    ids = {row['id'] for row in works if row.get('id')}
    external = {(row['type'], row['tmdb_id']) for row in works if row.get('tmdb_id')}
    if not ids and not external:
        return
    entry = TrackedEntry
    rows = await db.execute(select(Media.id, Media.media_type, Media.tmdb_id, entry.status)
        .outerjoin(entry, (entry.user_id == viewer.id) & (entry.media_id == Media.id))
        .where(or_(Media.id.in_(ids), tuple_(Media.media_type, Media.tmdb_id).in_(external)))
        .order_by(Media.id))
    by_id, by_external = {}, {}
    for identifier, media_type, native, status in rows:
        by_id[identifier] = (identifier, status)
        by_external[(media_type.value, native)] = (identifier, status)
    for work in works:
        match = by_id.get(work.get('id')) or by_external.get((work['type'], work.get('tmdb_id')))
        if match:
            work['id'], work['list_status'] = match


def remote_person_works(profile, kind):
    credits = profile.get("combined_credits") or {}
    if not isinstance(credits, dict):
        return []
    rows = []
    for role in PERSON_ROLES if kind == "person" else (kind,):
        acting = role == 'actor'
        for raw in credits.get("cast" if acting else "crew") or []:
            if not isinstance(raw, dict):
                continue
            job = 'Actor' if acting else raw.get('job')
            if not work_credit(job, raw.get('character')) or not acting and str(job).strip().casefold() in ACTING:
                continue
            if item := remote_work(raw, None, acting=acting):
                rows.append({**item, '_credit_role': role})
    return rows


def prepare_person_works(profile):
    """Keep policy-independent card inputs partitioned by credit role."""
    sections = {role: [] for role in PERSON_ROLES}
    for row in remote_person_works(profile, 'person'):
        metadata = row['_metadata']
        row['_metadata'] = {field: metadata[field] for field in contributor_read_model.SCREEN_POLICY_FIELDS
                            if field in metadata}
        sections[row['_credit_role']].append(row)
    return sections


async def indexed_role_counts(db, entity_id):
    if entity_id is not None:
        row = (await db.execute(select(ContributorSearch.actor_count, ContributorSearch.staff_count,
            ContributorSearch.game_actor_count, ContributorSearch.game_staff_count)
            .where(ContributorSearch.entity_id == entity_id))).one_or_none()
        if row:
            return dict(zip(PERSON_ROLES, row[:2])), dict(zip(PERSON_ROLES, row[2:]))
    return dict.fromkeys(PERSON_ROLES, 0), dict.fromkeys(PERSON_ROLES, 0)


def screen_role_counts(rows):
    works = {role: set() for role in PERSON_ROLES}
    for row in rows:
        identity = (row['type'], row['tmdb_id']) if row.get('tmdb_id') else row['key']
        works[row['_credit_role']].add(identity)
    return {role: len(identities) for role, identities in works.items()}


def provider_category_candidates(works):
    local_ids = []
    provider_ids = []
    for row in works:
        if row['key'].startswith('catalogue:'):
            local_ids.append(int(row['key'].removeprefix('catalogue:')))
        elif row.get('tmdb_id'):
            provider_ids.append((f"tmdb.{row['type']}", str(row['tmdb_id'])))
    queries = []
    if local_ids:
        queries.append(select(CatalogueEntity.id.label('entity_id'),
            (literal('catalogue:') + CatalogueEntity.id.cast(String)).label('work_key'))
            .where(CatalogueEntity.id.in_(local_ids)))
    if provider_ids:
        identity = CatalogueIdentity
        queries.append(select(identity.entity_id,
            (func.replace(identity.namespace, 'tmdb.', '') + ':' + identity.external_id).label('work_key'))
            .where(tuple_(identity.namespace, identity.external_id).in_(provider_ids)))
    return (union_all(*queries) if len(queries) > 1 else queries[0]).subquery() if queries else None


def category_evidence(candidates, exclusions):
    snapshot = MetadataSnapshot
    return exists(select(1).where(
        snapshot.entity_id == candidates.c.entity_id, snapshot.provider.in_(('tmdb', 'tvdb')),
        snapshot.kind.in_(('movie', 'series')), category_exclusion(snapshot.payload, exclusions),
    ))


async def exclude_provider_categories(db, works, exclusions):
    """Check linked title snapshots without transferring their metadata or credits."""
    candidates = provider_category_candidates(works)
    if candidates is None:
        return works
    excluded = set(await db.scalars(select(candidates.c.work_key).where(category_evidence(candidates, exclusions))))
    return [row for row in works if row['key'] not in excluded]


async def provider_category_flags(db, works, *, studio):
    candidates = provider_category_candidates(works)
    if candidates is None:
        return {}
    snapshot = MetadataSnapshot
    if studio:
        # Hit ix_catalogue_snapshot_awards_entity directly instead of detoasting
        # every work's full MetadataSnapshot payload in correlated subqueries.
        rows = await db.scalars(
            select(candidates.c.work_key)
            .distinct()
            .select_from(
                candidates.join(snapshot, snapshot.entity_id == candidates.c.entity_id)
            )
            .where(
                snapshot.provider.in_(('tmdb', 'tvdb')),
                snapshot.kind.in_(('movie', 'series')),
                category_exclusion(snapshot.payload, (AWARDS_SHOW,)),
            )
        )
        return {key: [AWARDS_SHOW] for key in rows}
    categories = sorted(EXCLUDABLE_CATEGORIES)
    agg_checks = [func.bool_or(category_exclusion(snapshot.payload, (category,))) for category in categories]
    rows = await db.execute(
        select(candidates.c.work_key, *agg_checks)
        .select_from(
            candidates.join(snapshot, snapshot.entity_id == candidates.c.entity_id)
        )
        .where(
            snapshot.provider.in_(('tmdb', 'tvdb')),
            snapshot.kind.in_(('movie', 'series')),
        )
        .group_by(candidates.c.work_key)
    )
    return {
        key: [category for category, present in zip(categories, values, strict=True) if present]
        for key, *values in rows
    }


def studio_positions(cursor):
    positions = [0, 1, 0, 1, 0]
    if cursor:
        parsed = json.loads(cursor)
        if not isinstance(parsed, dict):
            raise ValueError("Invalid timeline cursor")
        positions = parsed.get("positions")
        if (not isinstance(positions, list) or len(positions) != 5
                or any(type(i) is not int or not 0 <= i <= 1_000_000 for i in positions)
                or any(not 1 <= positions[i] <= 501 for i in (1, 3))
                or any(positions[i] > 20 for i in (2, 4))):
            raise ValueError("Invalid timeline cursor")
    return positions


def studio_page_slots(media_type, cursor):
    try:
        positions = studio_positions(cursor)
    except ValueError:
        return []
    return [f'{media}:{page}' for media, start in (('movie', positions[1]), ('series', positions[3]))
            if media_type in ('all', media)
            for page in range(start, min(start + STUDIO_DISCOVERY_BUDGET, 501))]


async def discover_studio_page(native, media, page, provider_key, *, min_runtime=0, excluded_genres=()):
    return await (tmdb.discover_movies if media == 'movie' else tmdb.discover_shows)(
        page=page, with_companies=studio_companies(native), vote_count_min=0,
        excluded_genre_ids=excluded_genres, minimum_runtime=min_runtime if media == 'movie' else 0,
        sort_by='primary_release_date.desc' if media == 'movie' else 'first_air_date.desc', api_key=provider_key)


async def observed_studio_page(native, media, page, provider_key):
    response = await discover_studio_page(native, media, page, provider_key)
    rows = response.get('results')
    total = response.get('total_pages')
    if not isinstance(rows, list) or type(total) is not int:
        raise RuntimeError('Invalid studio discovery response')
    # Keep offsets for cursor compatibility and discard scores and hidden adult content.
    fields = (*contributor_read_model.SCREEN_POLICY_FIELDS, 'id', 'title', 'name',
              'poster_path', 'backdrop_path', 'release_date', 'first_air_date')
    return {'rows': [{field: row[field] for field in fields if field in row} if not row.get('adult') else {}
                     for row in rows], 'more': page < min(total, 500), 'observed': time()}


def refresh_studio_pages(factory, key, native, owner, due, *, token=_UNSET):
    if not due or key in _studio_refreshes or len(_studio_refreshes) >= 4:
        return
    if token is None:
        return

    async def refresh():
        try:
            resolved_token = token
            if resolved_token is _UNSET:
                async with factory() as conn:
                    resolved_token = await settings_store.get_user_tmdb_key(conn, owner)
            if not resolved_token:
                return
            pages = {}
            for slot, previous in due.items():
                media, page = slot.split(':')
                try:
                    async with asyncio.timeout(12):
                        pages[slot] = await observed_studio_page(native, media, int(page), resolved_token)
                except Exception:
                    pages[slot] = {**previous, 'retry_after': time() + 15 * 60}
            await contributor_career.save_studio_pages(factory, key, pages)
        except Exception:
            log.warning('Studio timeline refresh failed', exc_info=True)
        finally:
            _studio_refreshes.pop(key, None)

    _studio_refreshes[key] = asyncio.create_task(refresh())


async def studio_timeline(db, viewer, known, native, provider_key, *, media_type, list_scope, show_anime, cursor, scope,
                          min_runtime=0, excluded_genres=(), saved_pages=None, saved_awards=(), document=None,
                          key_checked=False, defer_cold=False, extra_known_external=(), extra_local_more=False):
    positions = studio_positions(cursor)
    if cursor and json.loads(cursor).get('scope') != scope:
        raise ValueError('Invalid timeline cursor')
    durable = saved_pages is not None
    acquired, due = {}, {}
    owner = viewer.id if viewer else -1
    # Three sorted streams: complete known works, movie discovery and series
    # discovery. Retain provider offsets so later pages cannot jump backwards.
    known_external = {(w["type"], w.get("tmdb_id")) for w in known if w.get("tmdb_id")}
    for entry_key in extra_known_external:
        if isinstance(entry_key, str) and ":" in entry_key:
            kind_part, id_part = entry_key.split(":", 1)
            if id_part.isdigit():
                known_external.add((kind_part, int(id_part)))

    def eligible_rows(raw_rows, media):
        candidates = [remote_work(row, media) for row in raw_rows]
        return [row if row and (row['type'], row['tmdb_id']) not in known_external
                and matches_result_filters(row['_metadata'], row['type'], min_runtime=min_runtime, excluded_genres=excluded_genres)
                and anime_visible(row['_metadata'], show_anime) else None for row in candidates]

    saved_awards = set(saved_awards)
    local = [w for w in known if (media_type == "all" or w["type"] == media_type)
             and (list_scope != "out" or not w.get("list_status"))]
    local.sort(key=lambda w: (w.get("release_date") or "", w["key"]), reverse=True)
    buffers, requests = {}, 0
    types = [("movie", 1, 2), ("series", 3, 4)]
    output = []
    while len(output) < PAGE_SIZE:
        heads = [(local[positions[0]], 0)] if positions[0] < len(local) else []
        unresolved = False
        for media, page_slot, index_slot in types:
            if media_type not in ("all", media):
                positions[page_slot] = 501
            while positions[page_slot] <= 500:
                provider_page = positions[page_slot]
                buffer_key = (media, provider_page)
                if buffer_key not in buffers:
                    if requests >= STUDIO_DISCOVERY_BUDGET:
                        unresolved = True
                        break
                    requests += 1
                    was_saved = False
                    if durable:
                        slot = f'{media}:{provider_page}'
                        saved = saved_pages.get(slot)
                        was_saved = saved is not None
                        if saved is None:
                            if defer_cold and (provider_key or not key_checked):
                                raise ContributorCold
                            if provider_key is None and not key_checked:
                                provider_key = await settings_store.get_user_tmdb_key(db, owner)
                                key_checked = True
                            if not provider_key:
                                raise RuntimeError('Studio discovery is unavailable')
                            saved = acquired[slot] = await observed_studio_page(native, media, provider_page, provider_key)
                        elif max(saved['observed'] + STUDIO_PAGE_TTL, saved.get('retry_after', 0)) <= time():
                            due[slot] = saved
                        raw_rows, next_page = saved['rows'], saved['more']
                    else:
                        response = await discover_studio_page(native, media, provider_page, provider_key,
                            min_runtime=min_runtime, excluded_genres=excluded_genres)
                        raw_rows = response.get('results') or []
                        next_page = provider_page < min(response.get('total_pages') or 1, 500)
                    candidates = eligible_rows(raw_rows, media)
                    if list_scope == 'out':
                        await attach_list_membership(db, viewer, [r for r in candidates if r])
                        candidates = [r if r and not r.get('list_status') else None for r in candidates]
                    if AWARDS_SHOW in excluded_genres:
                        if was_saved:
                            candidates = [row if row and row['key'] not in saved_awards else None for row in candidates]
                        else:
                            allowed_keys = {row['key'] for row in await exclude_provider_categories(
                                db, [row for row in candidates if row], (AWARDS_SHOW,))}
                            candidates = [row if row and row['key'] in allowed_keys else None for row in candidates]
                    buffers[buffer_key] = (candidates, next_page)
                candidates, more = buffers[buffer_key]
                while positions[index_slot] < len(candidates) and candidates[positions[index_slot]] is None:
                    positions[index_slot] += 1
                if positions[index_slot] < len(candidates):
                    heads.append((candidates[positions[index_slot]], index_slot))
                    break
                positions[page_slot] = provider_page + 1 if more else 501
                positions[index_slot] = 0
        if unresolved or not heads:
            break
        item, position_slot = max(heads, key=lambda pair: (pair[0].get("release_date") or "", pair[0]["key"]))
        output.append(item)
        positions[position_slot] += 1
    for media, page_slot, index_slot in types:
        buffer = buffers.get((media, positions[page_slot]))
        if buffer:
            candidates, has_next = buffer
            while positions[index_slot] < len(candidates) and candidates[positions[index_slot]] is None:
                positions[index_slot] += 1
            if positions[index_slot] >= len(candidates):
                positions[page_slot] = positions[page_slot] + 1 if has_next else 501
                positions[index_slot] = 0
    more = extra_local_more or positions[0] < len(local) or any(positions[i] <= 500 for i in (1, 3))
    if acquired or due:
        factory = async_sessionmaker(db.bind, expire_on_commit=False)
        if acquired:
            await db.commit()
            await contributor_career.save_studio_pages(factory, document, acquired)
        refresh_studio_pages(factory, document, native, owner, due, token=provider_key if key_checked else _UNSET)
    return output, more, json.dumps({"scope": scope, "positions": positions}, separators=(",", ":")) if more else None


def contributor_route_key(kind, key):
    namespace, raw_id = key.split(":")
    native = positive_id(raw_id) if namespace == "tmdb" else None
    if kind == 'studio' and native:
        native = studio_root(native)
    return namespace, int(raw_id) if namespace == 'catalogue' else str(native) if native else raw_id, native


def contributor_binding(kind, namespace, raw_id, native):
    """Resolve the route key and canonical provider binding in one outer-query row."""
    expected_kind, provider_kind = ("organization", "company") if kind == "studio" else ("person", "person")
    source = aliased(CatalogueEntity)
    root = func.coalesce(source.canonical_person_id, source.canonical_company_id, source.id)
    requested = select(native.label('native')).subquery()
    if namespace == "catalogue":
        origin = requested.outerjoin(source, source.id == raw_id)
    else:
        binding = aliased(CatalogueIdentity)
        origin = requested.outerjoin(binding, (binding.namespace == f"tmdb.{provider_kind}") &
            (binding.external_id == raw_id)).outerjoin(source, binding.entity_id == source.id)
    target = aliased(CatalogueEntity)
    identity = CatalogueIdentity
    digits = case((identity.external_id.op('~')(r'^[0-9]{1,10}$'), cast(identity.external_id, BigInteger)))
    provider_id = select(case((digits.between(1, 2147483647), digits))).where(
        identity.entity_id == target.id, identity.namespace == f'tmdb.{provider_kind}'
    ).order_by(identity.id).limit(1).correlate(target).scalar_subquery()
    bound_native = case((source.id.is_(None), requested.c.native), else_=provider_id)
    if kind == 'studio':
        bound_native = studio_root_expression(bound_native)
    statement = select(target.id.label('entity_id'), bound_native.label('native')).select_from(
        origin.outerjoin(target, target.id == root)).where(or_(
            source.id.is_(None) if namespace == 'tmdb' else False,
            (source.kind == expected_kind) & (target.kind == expected_kind)))
    return statement.cte('contributor_binding')


def contributor_binding_columns(binding):
    identity = CatalogueIdentity
    identities = select(func.jsonb_agg(aggregate_order_by(func.jsonb_build_object(
        'namespace', identity.namespace, 'external_id', identity.external_id), identity.id))).where(
        identity.entity_id == binding.c.entity_id).correlate(binding).scalar_subquery()
    return (CatalogueEntity, binding.c.native, identities)


async def resolve_contributor(db, kind, key, *, include_identities=False):
    namespace, raw_id, native = contributor_route_key(kind, key)
    binding = contributor_binding(kind, namespace, raw_id, literal(native, BigInteger))
    row = (await db.execute(select(*contributor_binding_columns(binding)).select_from(
        binding.outerjoin(CatalogueEntity, CatalogueEntity.id == binding.c.entity_id)))).one_or_none()
    if row is None:
        return None
    entity, native, identities = row
    return (entity, native, [SimpleNamespace(**identity) for identity in identities or ()]) if include_identities else (entity, native)


async def _contributor_page_uncached(db, viewer, *, kind, key, media_type="all", list_scope="all", status="", page=1, cursor=None,
                           source="", sharing=False, role=None, include_tab_snapshot=False, category_candidates=False,
                           membership_revision=None, prefetched_career=None, prefetched_tmdb_key=_UNSET,
                           defer_cold=False):
    from core.game_access import allowed, require
    from core.screen_membership import bounded_work_ids
    if media_type == 'game':
        require(viewer)
    games = media_type == "game"
    if not viewer or games or list_scope != 'all' or status:
        membership_revision = None
    unified = kind == "person"
    appearance_revision = None
    if cursor and not games:
        if (kind == 'actor' or unified and role == 'actor') and re.fullmatch(r'appearance:[0-9]{1,19}', cursor):
            appearance_revision = int(cursor.removeprefix('appearance:'))
            if appearance_revision > 2**63 - 1:
                raise ValueError('Invalid appearance cursor')
        elif kind != 'studio' or source == 'local':
            raise ValueError('Invalid timeline cursor')
    canonical_facts, prepared_profile, profile_pending = None, None, False
    provider_timeline = kind == 'studio' and not games and source != 'local' and list_scope != 'in' and not status
    studio_pages = studio_page_slots(media_type, cursor) if provider_timeline else []
    use_career = not games and not sharing
    can_slice_studio = bool(
        kind == 'studio' and studio_pages and page == 1 and not cursor
        and list_scope == 'all' and not status and not sharing
    )
    prepared = None
    observed = False
    if use_career:
        if prefetched_career is not None:
            resolved, prepared, observed = prefetched_career
        else:
            resolved, prepared, observed = await contributor_career.read(
                db, kind, key, viewer, role=role, studio_pages=studio_pages,
                include_tab_snapshot=include_tab_snapshot, membership_revision=membership_revision,
                include_viewer_overlay=bool(viewer and membership_revision is None),
                slice_studio_page1=can_slice_studio, media_type=media_type,
            )
    else:
        resolved = await resolve_contributor(db, kind, key, include_identities=True)
    if resolved is None:
        return None
    entity, native, identities = resolved
    # Decide from the same authorized read that supplies warm pages. The
    # skeleton's follow-up runs the normal acquisition and publication path.
    if defer_cold and games and not sharing and page == 1 and not cursor:
        raise ContributorCold
    defer_cold = defer_cold and use_career and page == 1 and not cursor
    if defer_cold and prepared is None:
        raise ContributorCold
    career, prepared_filters, prepared_anime = None, None, None
    prepared_game_counts = {}
    prepared_game_counts_indexed = False
    initial_key = None
    checked_key = False
    if use_career and (entity or native):
        identity = entity.id if entity else None
        # Provider-only URLs need identity evidence before publication.
        # Skip the local-only build when this visit will acquire a profile.
        # This avoids publishing twice and returning a stale first page.
        if not unified and not prepared and not cursor and native and entity and not observed:
            checked_key = True
            initial_key = (prefetched_tmdb_key if prefetched_tmdb_key is not _UNSET
                           else await settings_store.get_user_tmdb_key(db, viewer.id if viewer else -1))
        can_build = not native or observed or entity is not None and not initial_key
        if prepared is None and not cursor and can_build and await contributor_career.build(db, kind, identity, native):
            resolved, prepared, _ = await contributor_career.read(db, kind, key, viewer, role=role, studio_pages=studio_pages,
                include_tab_snapshot=include_tab_snapshot, membership_revision=membership_revision,
                include_viewer_overlay=bool(viewer and membership_revision is None),
                slice_studio_page1=can_slice_studio, media_type=media_type)
            if resolved is None:
                return None
            entity, native, identities = resolved
        if prepared:
            data, expires, scheduled, attempts, requested_by, show_anime, runtime, categories, game_actor, game_staff = prepared
            actor_revision = data['views'].get('actor', {}).get('revision')
            # An earlier continuation still reads the historical appearance projection.
            if appearance_revision is None or appearance_revision == actor_revision:
                career = data
                prepared_profile = career['profile'] or None
                owner = viewer.id if viewer else None
                now = contributor_read_model.evidence.now()
                profile_pending = bool(not prepared_profile and requested_by == owner and attempts
                                       and (scheduled or expires and expires > now))
                prepared_anime = show_anime if show_anime is not None else True
                prepared_filters = result_filter_values(runtime, categories)
                if allowed(viewer):
                    prepared_game_counts = {'actor': game_actor or 0, 'staff': game_staff or 0}
                    prepared_game_counts_indexed = (game_actor is not None or game_staff is not None)
                if data.get('doc_stale'):
                    contributor_career.schedule(db.bind, kind, entity.id if entity else None, native)
                if prepared_profile and native and not scheduled and (expires is None or expires <= now):
                    if kind == 'studio':
                        await contributor_read_model.company_profile(db, native, viewer,
                            (prepared_profile, expires, scheduled, 0, None), refresh=True)
                    else:
                        from core.contributor_availability import movie_domains
                        await movie_domains(db, viewer, 'person', native, ())
                        await db.commit()
    prepare_person = native and kind != 'studio' and not games
    if career is None and not games and kind == 'studio' and (entity or native):
        canonical_facts, prepared_profile, profile_pending = await contributor_read_model.studio_inputs(
            db, entity.id if entity else None, native, viewer, refresh=not sharing)
    if career is None and prepare_person:
        canonical_facts, prepared_profile, profile_pending = await contributor_read_model.person_inputs(
            db, entity.id if entity else None, native, kind, viewer, refresh=not sharing)
    if career is not None:
        views = career['views']
        local = [row for mode, view in views.items() for row in view['works'] if unified or mode == kind]
    else:
        local = [] if games else await known_works(db, entity, native, kind, viewer, canonical_facts=canonical_facts)
    game_backed_studio=False
    if not games and entity and not native and not local and not allowed(viewer):
        return None
    if not games and kind == 'studio' and entity and not native and not local:
        from core.game_contributor_works import game_credits
        game_backed_studio=bool(await db.scalar(select(select(game_credits(entity.id, kind).c.id).exists())))
        if not game_backed_studio:
            return None  # A broadcaster-only organization is not a production studio.
    attrs = dict(entity.attributes or {}) if entity else {}
    imdb_state=None
    company_state=None
    imdb_profile={}
    if games and kind=='studio' and entity:
        from core.game_company_works import status as company_status
        company_state=await company_status(db,entity.id,enqueue=True)
        await db.commit()
    legacy = None
    if career is not None:
        legacy = contributor_career.legacy_profile(career)
    elif native and kind != 'studio':
        if games:
            fields = ('birthday','deathday','place_of_birth','known_for_department','also_known_as',
                'origin_country','country','homepage','imdb_id','biography','profile_path','image_url')
            row = (await db.execute(select(Media.title, Media.overview, Media.poster_path,
                *(Media.tmdb_data[field].label(field) for field in fields)).where(
                Media.media_type == MediaType.person, Media.tmdb_id == native).order_by(Media.id).limit(1))).mappings().first()
            if row:
                legacy = SimpleNamespace(title=row['title'], overview=row['overview'], poster_path=row['poster_path'],
                    tmdb_data={field: row[field] for field in fields if row[field] is not None})
        else:
            legacy = await db.scalar(select(Media).where(Media.media_type == MediaType.person, Media.tmdb_id == native).order_by(Media.id).limit(1))
    if legacy:
        attrs = {**(legacy.tmdb_data or {}), **attrs}
    prepare_studio = native and kind == 'studio' and not games
    profile_pending = profile_pending and bool(entity or legacy or local)
    profile = prepared_profile or {}
    notice = SAVED_INFORMATION if profile_pending else None
    # A Games portfolio already has its own source identity and profile. Do not
    # hold its first usable cards behind an unrelated TMDB profile request.
    saved_game_identity = games and entity and (kind=='studio' or any(row.namespace=='imdb.person' for row in identities))
    saved_pages = (career.get('timeline') or {}) if career is not None and studio_pages else None
    provider_cursor = kind == 'studio' and not games and cursor and source != 'local'
    needs_profile = not prepared_profile and not profile_pending
    if unified:
        # Both /actors and /person render locally. A provider-only URL
        # without even a name keeps its shell until the bounded worker runs.
        provider_key = None
        if native and not sharing and needs_profile and not cursor and page == 1 and (
                not entity or not games and not observed):
            from core.contributor_availability import movie_domains
            _, pending, _ = await movie_domains(db, viewer, 'person', native, PERSON_ROLES)
            await db.commit()
            if pending and not (entity or legacy or local):
                raise ContributorCold
    elif checked_key:
        provider_key = initial_key
    elif prefetched_tmdb_key is not _UNSET:
        provider_key = prefetched_tmdb_key
    elif native and not saved_game_identity and (needs_profile or (provider_timeline or provider_cursor) and not saved_pages):
        provider_key = await settings_store.get_user_tmdb_key(db, viewer.id if viewer else -1)
    else:
        provider_key = None
    if provider_key and needs_profile and native and not saved_game_identity:
        if defer_cold:
            raise ContributorCold
        try:
            async with asyncio.timeout(12):
                profile = await (tmdb.get_company(native, api_key=provider_key) if kind == "studio" else (tmdb.get_person_profile if games else tmdb.get_person)(native, api_key=provider_key))
                # Reject an unexpected provider response rather than borrowing another person's data.
                if positive_id(profile.get("id")) != native:
                    raise ValueError("Provider identity mismatch")
        except Exception as error:
            if profile and positive_id(profile.get("id")) != native:
                profile = {}
            notice = SAVED_INFORMATION
            status_code = error.response.status_code if isinstance(error, HTTPStatusError) else None
            retry_profile = status_code not in (401, 403) and not (prepare_studio and status_code == 404)
            if (prepare_person or prepare_studio) and not sharing and retry_profile:
                try:
                    await contributor_read_model.queue_profile(db, native, viewer, studio=bool(prepare_studio))
                except SQLAlchemyError:
                    log.warning('Failed to queue contributor profile refresh', exc_info=True)
                    await db.rollback()
    if kind!='studio' and native and profile and not prepared_profile and not sharing:
        from core.person_identities import verified_tmdb_person
        from core.catalogue import IdentityConflict
        # Reuse the already requested profile's explicit external identifier.
        imdb_id=profile.get('imdb_id')
        # Reuse the explicit ID from the cached profile when available. A
        # profile with no IMDb ID has no new binding to attempt.
        if imdb_id and (not entity or (not entity.image_url and profile.get('profile_path') and 'image_url' not in (entity.protected_fields or [])) or not any(
            row.namespace=='imdb.person' and row.external_id==imdb_id for row in identities)):
            try:
                linked=await verified_tmdb_person(db,native,profile)
                if linked:
                    entity=linked
                    identities=list(await db.scalars(select(CatalogueIdentity).where(CatalogueIdentity.entity_id==entity.id)))
                    attrs=dict(entity.attributes or {})
                    if not games:local=await known_works(db,entity,native,kind,viewer)
                    await db.commit()
            except IdentityConflict:
                pass  # Useful profile/works survive conflicting identifiers.
            except SQLAlchemyError:
                log.warning('Failed to persist verified TMDB person identity', exc_info=True)
                await db.rollback()
    if prepare_person and profile and not prepared_profile and not sharing:
        try:
            await contributor_read_model.remember_person_profile(db, native, profile)
        except SQLAlchemyError:
            log.warning('Failed to persist person profile evidence', exc_info=True)
            await db.rollback()
    if prepare_studio and profile and not prepared_profile and not sharing:
        try:
            await contributor_read_model.remember_company_profile(db, native, profile)
        except SQLAlchemyError:
            log.warning('Failed to persist company profile evidence', exc_info=True)
            await db.rollback()
    if use_career and not cursor and native and not prepared_profile and (profile or entity and career is None):
        if await contributor_career.build(db, kind, entity.id if entity else None, native) and studio_pages:
            saved_pages = saved_pages or {}
        if profile and career is not None:
            # Merge the just-fetched credits even if publication lost a race.
            # The prior document may only contain the requested role.
            career = None
            facts = await contributor_read_model.credit_facts(db, contributor_career.members(kind,
                entity.id if entity else None, native), studio=kind=='studio', key=None, revisions=None)
            local = await known_works(db, entity, native, kind, viewer, canonical_facts=facts)
    remote = []
    if kind != 'studio' and not games and career is None:
        sections = profile.get('screen_works')
        remote = ([row for section in sections.values() for row in section] if sections is not None
                  else remote_person_works(profile, kind))
    if games and kind!='studio' and entity:
        ids=[row.external_id for row in identities if row.namespace=='imdb.person']
        if len(ids)==1:
            from core.game_imdb_enrichment import request as admit_person
            from core.game_imdb_person import JOB, view as person_view
            admitted=await admit_person(db,ids[0],kind=JOB,entity_id=entity.id)
            imdb_state=await person_view(db,ids[0],state=admitted,check_mapping=True)
            await db.commit()
            # Restricted profiles must never become public person biographies.
            imdb_profile=imdb_state.get('profile') or {}
    if games and entity and company_state and company_state.get('pending'):
        from core import game_bulk
        ids=[row.external_id for row in identities if row.namespace=='igdb.company']
        if ids:
            await game_bulk.request(db,entity.id,kind,ids[0]);await db.commit()
    if not entity and not legacy and not profile.get("name") and not local:
        return None
    # Empty cached fields must not hide a real provider value. Explicitly
    # protected empty fields are intentional edits and remain authoritative.
    protected = set(entity.protected_fields or []) if entity else set()
    attrs = {**profile, **{field:value for field,value in attrs.items()
        if value not in (None, '', [], {}) or 'attributes.' + field in protected}}
    if games:
        attrs={**imdb_profile,**{field:value for field,value in attrs.items()
            if value not in (None,'',[],{}) or 'attributes.'+field in protected}}
    name = entity.name if entity else legacy.title if legacy else profile.get("name")
    # Cached company records and people credits supply names even without API keys.
    if not entity and not legacy and not profile.get("name") and native:
        fields = ("studios",) if kind == "studio" else ("cast", "directors", "writers")
        cache = await db.scalar(select(TitleCredits).where(or_(*[getattr(TitleCredits, f).contains([{"id": native}]) for f in fields])).limit(1))
        raw = next((p for f in fields for p in getattr(cache, f) or [] if isinstance(p, dict) and positive_id(p.get("id")) == native), {}) if cache else {}
        if not raw and local:
            media = await db.get(Media, local[0]["id"])
            raw = next((p for p in (media.tmdb_data or {}).get("production_companies" if kind == "studio" else "created_by") or [] if isinstance(p, dict) and positive_id(p.get("id")) == native), {}) if media else {}
        name = raw.get("name") or name
        attrs = {**raw, **attrs}
    if not name:
        return None
    if provider_cursor and not (profile and (provider_key or saved_pages)):
        raise RuntimeError("Unable to load more studio works")
    role_options = []
    primary_label = None
    if not games:
        if career is not None:
            show_anime = prepared_anime
        else:
            from models import GlobalSettings
            settings = await db.get(GlobalSettings, 1)
            show_anime = True if settings is None else settings.show_anime
        local = [r for r in local if not r.get("_metadata", {}).get("adult") and anime_visible(r.get("_metadata", {}), show_anime)]
        remote = [r for r in remote if not r.get("_metadata", {}).get("adult") and anime_visible(r.get("_metadata", {}), show_anime)]
    first_screen = None
    if include_tab_snapshot and not games and career is None and (unified or kind=='studio'):
        from core.contributor_availability import screen_flags
        first_screen = screen_flags({mode:{'works':[row for row in local + remote
            if mode=='studio' or row['_credit_role']==mode]} for mode in (PERSON_ROLES if unified else ('studio',))})
    if unified:
        screen_counts, game_counts = {}, {}
        if career is not None:
            screen_counts, game_counts = career['counts'], prepared_game_counts
        elif entity and (games or allowed(viewer)):
            screen_counts, game_counts = await indexed_role_counts(db, entity.id)
        if not games and career is None:
            screen_counts = screen_role_counts(local + remote)
        counts = {mode: screen_counts.get(mode, 0) + game_counts.get(mode, 0) for mode in PERSON_ROLES}
        role_options = [mode for mode in PERSON_ROLES if counts[mode]]
        department = attrs.get('known_for_department')
        primary_label = primary_profession(department)[1]
        portfolio = game_counts if games else screen_counts
        kind = role or preferred_role(department, counts)
        if not role and not portfolio.get(kind) and any(portfolio.values()):
            kind = max(PERSON_ROLES, key=lambda mode: portfolio.get(mode, 0))
        if not games:
            local = [row for row in local if row['_credit_role'] == kind]
            remote = [row for row in remote if row['_credit_role'] == kind]
    if games and entity and imdb_state and imdb_state.get('works_pending',imdb_state.get('pending')):
        from core import game_bulk
        if ids := [row.external_id for row in identities if row.namespace == 'imdb.person']:
            await game_bulk.request(db, entity.id, kind, ids[0])
            await db.commit()
    game_result = None
    client_categories = {}
    reused_membership = {}
    if games:
        from core.game_contributor_works import works_page
        game_result = await works_page(db, viewer, entity.id if entity else None, kind,
            key=f'catalogue:{entity.id}' if entity else key, list_scope=list_scope, status=status,
            page=page, cursor=cursor)
        roles, works, list_count = game_result['roles'], game_result['works'], game_result['list_count']
        if unified:
            primary_label = game_primary_profession(roles, kind, attrs.get('known_for_department'))
        if entity and (company_state or imdb_state):
            from core.game_bulk import status as bulk_status
            if kind=='studio':company_state=await bulk_status(db,entity.id,kind,company_state,current=game_result['known_works'])
            else:imdb_state=await bulk_status(db,entity.id,kind,imdb_state,current=game_result['known_works'])
        if imdb_state:imdb_state['characters_pending']=any(work.get('characters_pending') for work in works)
        total, has_more, next_cursor = game_result['total'], game_result['has_more'], game_result['next_cursor']
        result_source, all_known, share_summary = 'local', [], None
        if sharing:
            released = [row for row in works if '0000' < (row.get('release_date') or '') <= date.today().isoformat()]
            latest = next((row for row in released if row.get('backdrop') or row.get('poster')), {})
            share_summary = {'games': game_result['known_works'], 'background': latest.get('backdrop') or latest.get('poster')}
    else:
        filters = prepared_filters if career is not None else await result_filters(db, viewer)
        studio_slice = career.get('studio_slice') if career is not None else None
        candidates = local if career is not None else merge_works(local + (remote if kind != 'studio' else []))
        exclusions = filters['excluded_genres']
        if studio_slice is not None:
            runtime_eligible = []
            all_known = candidates
        elif career is not None and set(exclusions) <= EXCLUDABLE_CATEGORIES:
            runtime_eligible = [r for r in candidates if matches_result_filters(
                r.get('_metadata') or {}, r['type'], min_runtime=filters['min_runtime'])]
            hidden = set(exclusions)
            all_known = [r for r in runtime_eligible if hidden.isdisjoint(r['category_ids'])]
        else:
            runtime_eligible = []
            all_known = [r for r in candidates
                         if matches_result_filters(r.get('_metadata') or {}, r['type'], **filters)]
            snapshot_exclusions = exclusions if kind != 'studio' else [value for value in exclusions if value == AWARDS_SHOW]
            if snapshot_exclusions:
                all_known = await exclude_provider_categories(db, all_known, snapshot_exclusions)
        known_works_count = studio_slice['known_works'] if studio_slice is not None else len(all_known)
        streams_provider = bool(provider_timeline and native and (provider_key or saved_pages) and profile)
        unbound = bool(career and (career.get('membership_unbound') or {}).get(kind))
        known_ids = None
        if career and career.get('membership_current'):
            known_ids = bounded_work_ids(all_known, allow_unbound=unbound and not streams_provider)
        library_available = career.get('unbound_library_available') if career else None
        empty_membership = bool(viewer and not streams_provider and library_available is not None
                                and (career.get('membership_empty') or {}).get(kind))
        private_window = bool(viewer and not streams_provider and known_ids is None and not empty_membership)
        compact_window = private_window and unbound and list_scope == 'all' and not status
        combined_window = private_window and not compact_window
        deferred_membership = bool(viewer and streams_provider and list_scope == 'all')
        roles = (sorted(studio_slice.get('roles') or [], key=lambda role: (role_order(role), role))
                 if studio_slice is not None
                 else sorted({role for row in all_known for role in row["roles"]}, key=lambda role: (role_order(role), role)))
        share_summary = None
        if sharing:
            share_rows = all_known
            if kind == 'studio' and native:
                # Count all observed public works, never a displayed page. A
                # search witness may intentionally retain partial coverage.
                from core.contributor_evidence import evidence_key, cached_evidence, eligible_work
                evidence_id, config = evidence_key('studio', native, filters, show_anime)
                evidence, _ = await cached_evidence(db, {evidence_id:config}, None, enqueue=False)
                payload = evidence.get(evidence_id) or {}
                if payload.get('works'):
                    discovered = [remote_work(raw, None) for raw in payload.get('works', [])
                        if eligible_work(raw, {'movie':'movie','tv':'series'}.get(raw.get('media_type')), filters, show_anime, released=True)]
                    share_rows = merge_works(all_known + [row for row in discovered if row])
            released = sorted((row for row in share_rows if '0000' < (row.get('release_date') or '') <= date.today().isoformat()),
                key=lambda row:(row['release_date'],row['key']), reverse=True)
            latest = next((row for row in released if row.get('backdrop') or row.get('poster')), {})
            share_summary = {'movies':sum(row['type']=='movie' for row in share_rows),
                'series':sum(row['type']=='series' for row in share_rows),
                'background':latest.get('backdrop') or latest.get('poster')}
        if empty_membership:
            list_count = 0
        elif known_ids is not None:
            list_count = None
        elif not private_window and not deferred_membership:
            await attach_list_membership(db, viewer, all_known)
            list_count = sum(bool(r.get('list_status')) for r in all_known) if viewer else None
        filtered = [r for r in all_known if (media_type == 'all' or r['type'] == media_type)
                    and (combined_window or (list_scope == 'all' or bool(r.get('list_status')) == (list_scope == 'in'))
                         and (not status or r.get('list_status') == status))]
        requested_appearance_revision = appearance_revision
        if kind == 'actor' and native and media_type != 'movie':
            if career is not None:
                if any(row['type'] == 'series' and row.get('tmdb_id') for row in filtered):
                    appearance_revision = career['views']['actor']['revision']
            else:
                from core.screen_appearances import apply_appearances
                appearance_revision = await apply_appearances(db, native, filtered, appearance_revision)
        if career is None:
            filtered.sort(key=contributor_career.work_order, reverse=True)
        viewer_overlay = career.get('viewer_overlay') if career is not None else None
        if combined_window:
            ordered = filtered if media_type == 'all' else filtered + [r for r in all_known if r['type'] != media_type]
            if viewer_overlay is not None:
                from core.contributor_screen_window import apply_window_overlay
                works, list_count, total, has_more, has_series = apply_window_overlay(
                    viewer_overlay, ordered, media_type=media_type, list_scope=list_scope, status=status, page=page,
                    page_size=PAGE_SIZE, local_only=unbound and list_scope == 'in')
            else:
                works, list_count, total, has_more, has_series = await read_window(
                    db, viewer, ordered, media_type=media_type, list_scope=list_scope, status=status, page=page,
                    page_size=PAGE_SIZE, local_only=unbound and list_scope == 'in')
            if not has_series:
                appearance_revision = requested_appearance_revision
        else:
            start = (page - 1) * PAGE_SIZE
            works = filtered[start:start + PAGE_SIZE]
            has_more = bool(studio_slice['has_more_local']) if studio_slice is not None else (start + PAGE_SIZE < len(filtered))
            total = known_works_count if studio_slice is not None else len(filtered)
        next_cursor = (f'appearance:{appearance_revision}'
                       if has_more and appearance_revision is not None else None)
        result_source = "local"
        if streams_provider:
            try:
                async with asyncio.timeout(12):
                    works, has_more, next_cursor = await studio_timeline(db, viewer, all_known, native, provider_key,
                        media_type=media_type, list_scope=list_scope, show_anime=show_anime, cursor=cursor,
                        scope=f"{key}:{studio_companies(native)}:{media_type}:{list_scope}:{json.dumps(filters, sort_keys=True)}",
                        saved_pages=saved_pages, saved_awards=(career or {}).get('timeline_awards') or (),
                        document=contributor_career.document_key(kind, entity.id if entity else None, native),
                        key_checked=prefetched_tmdb_key is not _UNSET, defer_cold=defer_cold,
                        extra_known_external=(studio_slice.get('known_external') or () if studio_slice is not None else ()),
                        extra_local_more=bool(studio_slice['has_more_local']) if studio_slice is not None else False,
                        **filters)
                result_source = "provider"
                total = None  # Local and provider pages overlap; never invent a combined total.
            except ContributorCold:
                raise
            except (ValueError, json.JSONDecodeError):
                raise ValueError("Invalid timeline cursor") from None
            except Exception:
                if cursor:
                    raise RuntimeError("Unable to load more studio works") from None
                notice = SAVED_INFORMATION
        if known_ids is not None and (not streams_provider or all(work.get('id') for work in works)):
            reused_membership = {'membership_work_ids': known_ids}
        elif empty_membership:
            for work in works:
                apply_editor_context(work, None, None, False, available=library_available, desired=False,
                                     include_background=False)
        elif compact_window or deferred_membership:
            # Reuse prefetched viewer overlay when studio timeline served cached pages (all timeline works included).
            if viewer_overlay is not None and (not streams_provider or saved_pages):
                from core.contributor_screen_window import apply_timeline_overlay
                list_count = apply_timeline_overlay(viewer_overlay, all_known, works, local_only=compact_window)
                if studio_slice is not None and studio_slice.get('list_count') is not None:
                    list_count = studio_slice['list_count']
            else:
                list_count = await read_timeline_editor(db, viewer, all_known, works, local_only=compact_window)
        elif not combined_window:
            await attach_contributor_editor_context(db, viewer, works)
        if category_candidates and runtime_eligible and exclusions and result_source == 'local' and list_scope == 'all' and not status:
            # Keep the existing visible page boundary and counts. Allow the
            # client to apply its display exclusions to a bounded public batch.
            if works:
                order = contributor_career.work_order
                newest, oldest = order(works[0]), order(works[-1])
                extra = [row for row in runtime_eligible if (media_type == 'all' or row['type'] == media_type)
                         and oldest <= order(row) <= newest and not hidden.isdisjoint(row['category_ids'])]
                works = works + extra[:PAGE_SIZE]
                client_categories = {'category_exclusions': exclusions}
        if kind == 'staff' and native and career is None and not sharing:
            from core.season_archive import apply_episode_credits
            await apply_episode_credits(db, native, works)
        if not client_categories:
            for work in works:
                work.pop('category_ids', None)
    links = []
    if native:
        links.append({"label": "TMDB", "href": f"https://www.themoviedb.org/{'company' if kind == 'studio' else 'person'}/{native}"})
    imdb_id = attrs.get("imdb_id")
    if isinstance(imdb_id, str) and re.fullmatch(r"nm[0-9]+", imdb_id):
        links.append({"label": "IMDb", "href": f"https://www.imdb.com/name/{imdb_id}/"})
    if homepage := public_url(attrs.get("homepage")):
        links.append({"label": "Official website", "href": homepage})
    description = entity.description if entity and (entity.description or 'description' in protected) else legacy.overview if legacy and legacy.overview else attrs.get("biography") or attrs.get("description")
    profile_image = poster(entity.image_url if entity and (entity.image_url or 'image_url' in protected) else legacy.poster_path if legacy and legacy.poster_path else attrs.get("profile_path") or attrs.get("logo_path") or attrs.get("image_url"))
    if entity and not games and kind != 'studio' and (path := person_portrait.tmdb_path(profile.get('profile_path'))):
        from core.catalogue import preferred_person_portrait

        current_image = poster(path)
        if preferred_person_portrait(entity, current_image, 'tmdb'):
            profile_image = current_image
    banner = public_url(attrs.get('studio_banner')) if kind == 'studio' else None
    if kind == 'studio' and not banner and 'attributes.studio_banner' not in protected:
        # Opaque JPEG logos become solid rectangles under the shared silhouette
        # treatment. Fall back to representative work artwork in that case.
        banner = profile_image if not re.search(r'\.jpe?g(?:[?#]|$)', profile_image or '', re.I) else None
    from core.studio_names import studio_name
    name = studio_display_name(native, studio_name(name)) if kind == 'studio' else name
    resolved_key=f'catalogue:{entity.id}' if entity else key
    tabs={}
    if include_tab_snapshot and (unified or kind=='studio'):
        from core.contributor_availability import contributor_tab_snapshot, prepared_screen_tabs
        game_roles=set()
        include_games=allowed(viewer)
        if include_games:
            if game_backed_studio or game_result and game_result['known_works']:
                game_roles.add(kind)
            if unified:
                game_roles.update(mode for mode,count in game_counts.items() if count)
        prepared_screen=prepared_screen_tabs(career)
        if kind=='studio' and not games:
            for work in works:
                if first_screen:
                    first_screen['studio'][work['type']] = True
                elif prepared_screen:
                    prepared_screen['studio'][work['type']] = 'available'
        game_evidence = career.get('game_tabs') if career else None
        if imdb_state:
            mapping = imdb_state.get('mapping') or {}
            if imdb_state.get('error'):
                game_evidence = {'retry_after':imdb_state.get('retry_after') or 60}
            elif imdb_state.get('complete') and not imdb_state.get('pending') and mapping.get('source_complete'):
                game_evidence = {'roles':mapping.get('role_coverage')}
        tabs=await contributor_tab_snapshot(db,'person' if unified else kind,resolved_key,entity,native,identities,
            include_games=include_games,game_roles=game_roles,first_screen=first_screen,
            prepared_tabs=(career['tabs'] or {}) if career is not None and 'tabs' in career else None,
            prepared_screen=prepared_screen,screen_current=bool(prepared_screen),
            game_evidence=game_evidence,
            game_counts_indexed=prepared_game_counts_indexed)
    response_payload = {"kind": kind, "key": resolved_key, "name": name, **tabs, **client_categories, **reused_membership,
        **({'role_options': role_options, 'primary_label': primary_label} if unified else {}),
        "banner": banner,
        "image": profile_image,
        "description": description, "birthday": attrs.get("birthday"), "deathday": attrs.get("deathday"),
        "place_of_birth": attrs.get("place_of_birth"), "department": attrs.get("known_for_department"),
        "aliases": [n for n in attrs.get("also_known_as") or [] if isinstance(n, str) and n != name],
        "countries": country_codes(attrs.get("origin_country") or attrs.get("country")), "headquarters": attrs.get("headquarters"),
        "links": links, "roles": roles, "works": works, "known_works": game_result["known_works"] if game_result else known_works_count, "list_count": list_count,
        "total": total, "page": page, "has_more": has_more, "notice": notice,
        "next_cursor": next_cursor, "source": result_source,
        **({'game_person_status':{key:value for key,value in imdb_state.items() if key!='profile'}} if imdb_state else {}),
        **({'game_company_status':company_state} if company_state else {}),
        **({'share_summary':share_summary} if sharing else {})}
    return response_payload


async def contributor_page(db, viewer, *, kind, key, media_type="all", list_scope="all", status="", page=1, cursor=None,
                           source="", sharing=False, role=None, include_tab_snapshot=False, category_candidates=False,
                           membership_revision=None, prefetched_career=None, prefetched_tmdb_key=_UNSET,
                           defer_cold=False):
    """Read a contributor page, coalescing anonymous public cache misses."""
    from core import local_search_ram

    cacheable = (
        viewer is None and media_type != 'game' and not sharing and not defer_cold
        and list_scope == 'all' and not status
    )
    cache_key = local_search_ram.make_key(
        db, 'public_contributor_page', kind, key, media_type, int(page),
        cursor, source, role, bool(include_tab_snapshot), bool(category_candidates),
    ) if cacheable else None

    async def build():
        return await _contributor_page_uncached(
            db, viewer, kind=kind, key=key, media_type=media_type, list_scope=list_scope,
            status=status, page=page, cursor=cursor, source=source, sharing=sharing,
            role=role, include_tab_snapshot=include_tab_snapshot,
            category_candidates=category_candidates, membership_revision=membership_revision,
            prefetched_career=prefetched_career, prefetched_tmdb_key=prefetched_tmdb_key,
            defer_cold=defer_cold,
        )

    def safe_to_cache(value):
        return bool(value and not value.get('notice') and not value.get('game_person_status')
                    and not value.get('game_company_status'))

    if cache_key is None:
        return await build()
    cached = local_search_ram.get(cache_key)
    if cached is not None:
        return cached
    loop = asyncio.get_running_loop()
    flight_key = (loop, cache_key)
    existing = _public_page_flights.get(flight_key)
    if existing is not None:
        return await asyncio.shield(existing)
    future = loop.create_future()
    _public_page_flights[flight_key] = future
    async def run_flight():
        try:
            # Recheck after admission so a request that raced a completed
            # builder does not repeat the database work.
            cached = local_search_ram.get(cache_key)
            value = cached if cached is not None else await build()
            if cached is None and safe_to_cache(value):
                local_search_ram.set_result(cache_key, value, is_empty=not value.get('works'))
            future.set_result(value)
        except BaseException as error:
            future.set_exception(error)
            future.exception()  # mark it retrieved for cancelled followers
        finally:
            _public_page_flights.pop(flight_key, None)

    # Keep the builder independent of the first subscriber. A disconnecting
    # caller must not cancel work needed by other concurrent readers.
    asyncio.create_task(run_flight())
    return await asyncio.shield(future)


async def read_contributor_details(db, viewer, kind, contributor_key, **options):
    from fastapi import HTTPException

    from core.game_contributor_works import GameWorksChanged
    from core.tracking_access import catalog_access
    from schemas_contributors import ContributorPage

    await catalog_access(db, viewer)
    if int(contributor_key.split(':')[1]) > 2147483647:
        raise HTTPException(422, 'Invalid contributor identifier')
    if not viewer and (options.get('list_scope', 'all') != 'all' or options.get('status')):
        raise HTTPException(401, 'Sign in to filter your list')
    try:
        result = await contributor_page(db, viewer, kind=kind, key=contributor_key, **options)
    except ContributorCold:
        raise HTTPException(202, 'Preparation required', headers={'Cache-Control': 'private, no-store'}) from None
    except GameWorksChanged:
        raise HTTPException(409, 'Game works changed. Refresh the works to continue.') from None
    except ValueError:
        raise HTTPException(422, 'Invalid timeline cursor') from None
    except RuntimeError:
        raise HTTPException(502, 'Unable to load more works. Try again.') from None
    if result is None:
        raise HTTPException(404, 'Contributor not found')
    return ContributorPage.model_validate(result)
