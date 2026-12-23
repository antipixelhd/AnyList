"""One-time Toolkittd imports into the personal Games list."""
import asyncio
import json
from datetime import date, datetime, timezone
from decimal import Decimal, ROUND_HALF_UP
from typing import Annotated, Literal

from pydantic import AfterValidator, BaseModel, ConfigDict, Field
from sqlalchemy import select
from sqlalchemy.orm import aliased, load_only

from core import catalogue, game_tracking, list_categories
from core.catalogue_normalize import igdb_steam_identities, igdb_version_release, image, normalize_igdb
from core.catalogue_providers import ProviderError
from core.game_browse_sources import BASE_FIELDS, GameBrowseSources
from core.game_release_bundles import original_ids as release_original_ids
from core.game_source_cache import session_factory
from core.game_title_match import title_formats
from core.game_types import candidate_fields, canonical_game, capabilities, igdb_game_class, mobile_only
from core.igdb_publication import local_links
from core.local_authority import backloggd_igdb_lookup
from models.catalogue import CatalogueEntity, CatalogueIdentity, GameRelease
from models.games import GameEntry
from core.tracking_rules import normalize_score
from schemas_games import GameStatus, Seconds

MAX_BYTES = 5 * 1024 * 1024
MAX_GAMES = 5000
BATCH_SIZE = 50
FIELDS = candidate_fields(BASE_FIELDS + ',alternative_names.name,external_games.uid,external_games.url,external_games.external_game_source.name')
STATUSES: dict[str, GameStatus] = {
    'completed': 'completed', 'mastered': 'completed', 'played': 'played',
    'shelved': 'paused', 'abandoned': 'dropped',
}


class ImportFacts(BaseModel):
    model_config = ConfigDict(extra='forbid')

    score: Annotated[float, Field(ge=0, le=10, allow_inf_nan=False), AfterValidator(normalize_score)] | None = None
    total_seconds: Seconds | None = None
    completion_seconds: Seconds | None = None
    start_date: date | None = None
    finish_date: date | None = None


class ImportGame(ImportFacts):
    work_id: Annotated[int, Field(gt=0, le=2147483647)]
    status: GameStatus
    existing: bool = False


class ImportSelection(BaseModel):
    games: list[ImportGame] = Field(min_length=1, max_length=MAX_GAMES)


class ImportResultGame(ImportGame):
    title: str
    image_url: str | None = None
    source_status: Literal['retired'] | None = None


class IgnoredGame(BaseModel):
    title: str
    reason: str
    image_url: str | None = None


class ImportSummary(BaseModel):
    games: list[ImportResultGame] = Field(default_factory=list)
    ignored: list[IgnoredGame] = Field(default_factory=list)

    def ignore(self, title, reason, image_url=None):
        self.ignored.append(IgnoredGame(title=title, reason=reason, image_url=image_url))


def parse_export(data):
    try:
        rows = json.loads(data.decode('utf-8-sig'))
    except (ValueError, RecursionError) as exc:
        raise ValueError('Choose a valid Toolkittd Backloggd JSON export.') from exc
    if not isinstance(rows, list) or rows and not any(isinstance(row, dict) and (
            'game_log' in row or {'id', 'name', 'playthroughs'} <= row.keys()) for row in rows):
        raise ValueError('Choose a Toolkittd Backloggd JSON export.')
    if len(rows) > MAX_GAMES:
        raise ValueError(f'Choose a Backloggd export with at most {MAX_GAMES:,} games.')
    return rows


def status_for(log) -> GameStatus | Literal['retired'] | None:
    # Toolkittd keeps a default status even when the only action was a like.
    if log.get('game_liked') is True and all(log.get(flag) is False for flag in (
            'is_play', 'is_playing', 'is_backlog', 'is_wishlist')):
        return None
    status = log.get('status')
    source_status = status.strip().lower() if isinstance(status, str) else None
    if source_status == 'retired':
        return 'retired'
    if log.get('is_playing') is True:
        return 'playing'
    if log.get('is_play') is True and source_status is not None:
        return STATUSES.get(source_status)
    if log.get('is_backlog') is True or log.get('is_wishlist') is True:
        return 'planning'
    return STATUSES.get(source_status) if source_status is not None else None


def score_for(value):
    # Toolkittd stores half-stars as units on a 0–10 scale.
    if type(value) not in (int, float) or not 0 < value <= 10:
        return None
    return max(.5, float((Decimal(str(value)) * 2).quantize(Decimal('1'), rounding=ROUND_HALF_UP) / 2))


def duration_seconds(record, hours_key, minutes_key):
    hours, minutes = record.get(hours_key, 0), record.get(minutes_key, 0)
    if all(type(value) is int and value >= 0 for value in (hours, minutes)):
        seconds = hours * 3600 + minutes * 60
        if 0 < seconds < 2**53:
            return seconds
    return 0


def play_date(value):
    if not isinstance(value, str) or len(value) != 10:
        return None
    try:
        parsed = date.fromisoformat(value)
        return parsed if parsed.isoformat() == value else None
    except ValueError:
        return None


def import_facts(item, log):
    playthroughs = item.get('playthroughs')
    dates = {'start_date': [], 'finish_date': []}
    played = 0
    first = {}
    if isinstance(playthroughs, dict):
        runs = [(key, run) for key, run in playthroughs.items() if isinstance(run, dict)]
        # Match Toolkittd's first playthrough, which enumerates numeric IDs in ascending order.
        _, first = min(runs, key=lambda pair: int(pair[0]) if pair[0].isascii()
            and pair[0].isdecimal() and len(pair[0]) <= 10 else 2**53, default=('', {}))
        for _, playthrough in runs:
            playtime = duration_seconds(playthrough, 'hours_played', 'mins_played')
            sessions = playthrough.get('play_dates')
            if not playtime and playthrough.get('sync_sessions') is True and isinstance(sessions, list):
                playtime = sum(duration_seconds(session, 'hours', 'minutes')
                               for session in sessions if isinstance(session, dict))
            played += playtime
            start = play_date(playthrough.get('start_date'))
            finish = play_date(playthrough.get('finish_date'))
            if start and finish and finish < start:
                continue
            if start:
                dates['start_date'].append(start)
            if finish:
                dates['finish_date'].append(finish)
    status = log.get('status')
    completion = duration_seconds(first, 'hours_finished', 'mins_finished') if (
        isinstance(status, str) and STATUSES.get(status.strip().lower()) == 'completed') else 0
    total = played if 0 < played < 2**53 else duration_seconds(log, 'total_hours', 'total_minutes')
    return ImportFacts(score=score_for(log.get('rating')), total_seconds=total or None,
        completion_seconds=completion or None,
        **{name: min(values, default=None) for name, values in dates.items()})


def missing_facts(game, entry):
    facts = {name: value for name in ImportFacts.model_fields if (value := getattr(game, name)) is not None
             and (entry is None or getattr(entry, name) is None)}
    start = (entry.start_date if entry else None) or facts.get('start_date')
    finish = (entry.finish_date if entry else None) or facts.get('finish_date')
    if start and finish and finish < start:
        if entry and entry.finish_date:
            facts.pop('start_date', None)
        else:
            facts.pop('finish_date', None)
    return facts


def result_game(work, status, facts, *, existing=False, source_status=None):
    return ImportResultGame(work_id=work.id, title=work.name, image_url=work.image_url,
        status=status, existing=existing, source_status=source_status, **facts)


def matches_title(title, name, attributes):
    # Local aliases can be strings, while IGDB returns name objects.
    names = [name]
    for field in ('alternative_names', 'former_names'):
        names.extend(item.get('name') if isinstance(item, dict) else item for item in attributes.get(field) or [])
    forms = title_formats(title)
    return any(forms & title_formats(name) for name in names)


async def catalogue_works(db, natives):
    if not natives:
        return {}
    rows = await db.execute(select(CatalogueIdentity.external_id, CatalogueEntity.id,
        CatalogueEntity.name, CatalogueEntity.image_url, CatalogueEntity.attributes)
        .join(CatalogueEntity, CatalogueEntity.id == CatalogueIdentity.entity_id)
        .where(CatalogueIdentity.namespace == 'igdb.game', CatalogueIdentity.external_id.in_(natives),
               CatalogueEntity.kind == 'game'))
    return {row.external_id: row for row in rows}


async def edition_parents(db, natives, candidates):
    """Match the edition title, but return only its trackable parent."""
    if not natives:
        return {}
    edition = aliased(CatalogueEntity)
    rows = await db.execute(select(CatalogueIdentity.external_id, edition.name.label('edition_name'),
        CatalogueEntity.id, CatalogueEntity.name, CatalogueEntity.image_url, CatalogueEntity.attributes)
        .select_from(CatalogueIdentity)
        .join(edition, edition.id == CatalogueIdentity.entity_id)
        .join(GameRelease, GameRelease.entity_id == edition.id)
        .join(CatalogueEntity, CatalogueEntity.id == GameRelease.work_id)
        .where(CatalogueIdentity.namespace == 'igdb.game_version', CatalogueIdentity.external_id.in_(natives),
               edition.kind == 'release', GameRelease.platform_namespace == 'igdb.version',
               GameRelease.platform_id == CatalogueIdentity.external_id, CatalogueEntity.kind == 'game'))
    return {row.external_id: row for row in rows
            if matches_title(candidates[row.external_id][0], row.edition_name, {})}


async def remember_editions(db, editions, works, pending):
    # Store only provider evidence. Never publish an edition as a game or reparent a release.
    for start in range(0, len(editions), BATCH_SIZE):
        await catalogue.write_lock(db)
        for native, source in editions[start:start + BATCH_SIZE]:
            work = works.get(pending[native])
            if not work or not capabilities(work.attributes).independent:
                continue
            try:
                async with db.begin_nested():
                    version = igdb_version_release(source)
                    release = await catalogue.upsert_entity(db, version['entity'], 'igdb')
                    old = await db.get(GameRelease, release.id)
                    if old and old.work_id != work.id:
                        raise catalogue.IdentityConflict('Conflicting edition parent')
                    if not old:
                        db.add(GameRelease(entity_id=release.id, work_id=work.id,
                            platform_namespace=version['platform_namespace'], platform_id=version['platform_id']))
                    await link_parent_app(db, work.id, canonical_game(source))
            except catalogue.IdentityConflict:
                del pending[native]
        await db.commit()


async def link_parent_app(db, work_id, root):
    """Only backfill an unclaimed, unambiguous app directly evidenced on the parent."""
    apps = {item['external_id'] for item in igdb_steam_identities(root)}
    if len(apps) != 1:
        return
    app = apps.pop()
    bound = await db.scalar(select(CatalogueIdentity.id).where(CatalogueIdentity.namespace == 'steam.app',
        (CatalogueIdentity.entity_id == work_id) | (CatalogueIdentity.external_id == app)).limit(1))
    if bound:
        return
    work = await db.get(CatalogueEntity, work_id)
    if not {'identities', 'steam.app'}.intersection(work.protected_fields or []):
        await catalogue.bind_identity(db, work_id, 'steam.app', app, 'igdb',
            {'cross_reference': {'namespace': 'igdb.game', 'external_id': str(root['id'])}})


async def resolve_missing(db, natives):
    if not natives:
        return {}
    source = GameBrowseSources(session_factory(db.bind))
    found = {}
    for start in range(0, len(natives), BATCH_SIZE):
        batch = natives[start:start + BATCH_SIZE]
        ids = ','.join(batch)
        with backloggd_igdb_lookup():
            rows = await source.igdb('games', f'fields {FIELDS}; where id=({ids}); limit {len(batch)};')
        if not isinstance(rows, list) or any(not isinstance(row, dict) or type(row.get('id')) is not int
                or str(row['id']) not in batch or not row.get('name') for row in rows):
            raise ProviderError('bad_response')
        found.update((str(row['id']), row) for row in rows)
    return found


async def existing_entries(db, user_id, work_ids):
    if not work_ids:
        return {}
    rows = await db.scalars(select(GameEntry).options(load_only(GameEntry.work_id, GameEntry.status,
        GameEntry.score, GameEntry.total_seconds, GameEntry.completion_seconds,
        GameEntry.start_date, GameEntry.finish_date, GameEntry.revision))
        .where(GameEntry.user_id == user_id, GameEntry.work_id.in_(work_ids)))
    return {row.work_id: row for row in rows}


async def preview(db, user_id, rows):
    summary = ImportSummary()
    candidates = {}
    unusable = []
    duplicates = []
    for index, row in enumerate(rows, 1):
        item = row if isinstance(row, dict) else {}
        title = item.get('name')
        title = title.strip()[:500] if isinstance(title, str) else ''
        native = str(item.get('id', ''))
        log = item.get('game_log')
        log = log if isinstance(log, dict) else {}
        if not title or not (native.isascii() and native.isdecimal() and len(native) <= 10 and 0 < int(native) <= 2147483647):
            summary.ignore(title or f'Row {index}', 'Missing game title or invalid ID')
            continue
        native = str(int(native))
        status = status_for(log)
        facts = import_facts(item, log)
        if not status and not missing_facts(facts, None):
            unusable.append((native, title))
        elif native in candidates:
            duplicates.append((native, title))
        else:
            candidates[native] = (title, facts, status)

    links = await asyncio.to_thread(local_links, list(candidates))
    for native, (_, parent) in links.items():
        if not parent:
            summary.ignore(candidates.pop(native)[0], 'Unavailable as a standalone AnyList game')
    works = await catalogue_works(db, candidates.keys() | {native for native, _ in unusable}
        | {parent for _, parent in links.values() if parent})
    unresolved = {native for native, (title, _, _) in candidates.items()
        if native not in works or not matches_title(title, works[native].name, works[native].attributes or {})
        or capabilities(works[native].attributes).game_class == 'unknown'}
    for native, (name, parent) in links.items():
        if not parent:
            continue
        if parent in works and matches_title(candidates[native][0], name, {}):
            works[native] = works[parent]
            unresolved.discard(native)
        else:
            unresolved.add(native)
    parents = await edition_parents(db, unresolved - links.keys(), candidates)
    works.update(parents)
    unresolved.difference_update(parents)
    # Release the read connection while waiting for provider admission.
    raw = {}
    if unresolved:
        await db.commit()
        raw = await resolve_missing(db, sorted(unresolved))
    pending = {}
    publication = {}
    for native, (title, _, _) in candidates.items():
        if native not in unresolved:
            pending[native] = native
            continue
        source = raw.get(native)
        if not source or not matches_title(title, source.get('name'), source):
            summary.ignore(title, 'No matching catalogue game')
            continue
        root = canonical_game(source)
        if (not root or not capabilities({'game_class': igdb_game_class(source)}).independent
                or not capabilities({'game_class': igdb_game_class(root)}).independent or mobile_only(source)):
            summary.ignore(title, 'Unavailable as a standalone AnyList game', image(source.get('cover')))
            continue
        root_native = str(root['id'])
        pending[native] = root_native
        previous = publication.get(root_native)
        if previous:
            preferred = root if native == root_native else previous
            ports = {port['id']: port for record in (previous, root) for port in record.get('ports') or []
                     if isinstance(port, dict) and type(port.get('id')) is int}
            root = {**preferred, 'ports': list(ports.values())}
        publication[root_native] = root

    roots = set(pending.values())
    missing = roots - works.keys()
    refresh = {native for native in roots & works.keys()
               if native in publication and capabilities(works[native].attributes).game_class == 'unknown'}
    to_publish = sorted(missing | refresh)
    for start in range(0, len(to_publish), BATCH_SIZE):
        batch = to_publish[start:start + BATCH_SIZE]
        await catalogue.write_lock(db)
        works.update(await catalogue_works(db, batch))
        for native in batch:
            if native in works and capabilities(works[native].attributes).game_class != 'unknown':
                continue
            try:
                async with db.begin_nested():
                    works[native] = await catalogue.upsert_entity(db, normalize_igdb(publication[native])['work'], 'igdb')
            except catalogue.IdentityConflict:
                continue
        await db.commit()

    editions = [(native, raw[native]) for native in pending if native in raw and raw[native].get('version_parent')]
    await remember_editions(db, editions, works, pending)
    for native, _ in editions:
        if native not in pending:
            summary.ignore(candidates[native][0], 'Conflicting catalogue identities')
    releases = await release_original_ids(db, {works[native].id for native in roots & works.keys()
        if capabilities(works[native].attributes).game_class == 'bundle'})
    if releases:
        originals = {row.id: row for row in await db.execute(select(CatalogueEntity.id,
            CatalogueEntity.name, CatalogueEntity.image_url, CatalogueEntity.attributes)
            .where(CatalogueEntity.kind == 'game', CatalogueEntity.id.in_(releases.values())))}
        for native in roots & works.keys():
            original = releases.get(works[native].id)
            if original in originals:
                works[native] = originals[original]
    roots_to_check = roots | {native for native, _ in unusable}
    existing = await existing_entries(db, user_id, {works[native].id for native in roots_to_check & works.keys()})
    for native, title in unusable:
        work = works.get(native)
        if work is None or work.id not in existing:
            summary.ignore(title, 'No supported Backloggd status', work.image_url if work else None)
    for native, title in duplicates:
        work = works.get(pending.get(native))
        if work is None or work.id not in existing:
            summary.ignore(title, 'Duplicate in this export', work.image_url if work else None)
    seen = set()
    for native, root in pending.items():
        title, facts, status = candidates[native]
        work = works.get(root)
        if work is None:
            summary.ignore(title, 'Conflicting catalogue identities')
        elif not capabilities(work.attributes).independent:
            summary.ignore(title, 'Unavailable as a standalone AnyList game', work.image_url)
        else:
            entry = existing.get(work.id)
            if work.id in releases:
                summary.ignore(title, 'Track the original game for this release', work.image_url)
                continue
            additions = missing_facts(facts, entry)
            if entry is not None and not additions:
                continue
            if entry is None and status is None:
                summary.ignore(title, 'No supported Backloggd status', work.image_url)
                continue
            if work.id in seen:
                if entry is None:
                    summary.ignore(title, 'Same AnyList game as another export entry', work.image_url)
                continue
            seen.add(work.id)
            retired = entry is None and status == 'retired'
            destination = entry.status if entry else 'played' if retired else status
            summary.games.append(result_game(work, destination, additions, existing=entry is not None,
                source_status='retired' if retired else None))
    await db.commit()
    return summary


async def apply(db, user_id, games):
    summary = ImportSummary()
    await game_tracking.lock_owner(db, user_id)
    ids = {game.work_id for game in games}
    works = {work.id: work for work in await db.execute(select(CatalogueEntity.id,
        CatalogueEntity.name, CatalogueEntity.image_url, CatalogueEntity.attributes)
        .where(CatalogueEntity.id.in_(ids), CatalogueEntity.kind == 'game'))}
    existing = await existing_entries(db, user_id, ids)
    releases = await release_original_ids(db, {work.id for work in works.values()
        if capabilities(work.attributes).game_class == 'bundle'})
    seen = set()
    for game in games:
        if game.work_id in seen:
            continue
        seen.add(game.work_id)
        work = works.get(game.work_id)
        if work is None or not capabilities(work.attributes).independent:
            summary.ignore(work.name if work else f'Game #{game.work_id}', 'Game is no longer available')
            continue
        entry = existing.get(work.id)
        if work.id in releases:
            summary.ignore(work.name, 'Track the original game for this release', work.image_url)
            continue
        if entry is None and game.existing:
            continue
        additions = missing_facts(game, entry)
        completion_source = 'backloggd' if 'completion_seconds' in additions else None
        if entry is not None:
            if not additions:
                continue
            for name, value in additions.items():
                setattr(entry, name, value)
            if completion_source:
                entry.completion_source = completion_source
            entry.revision += 1
        else:
            db.add(GameEntry(user_id=user_id, work_id=work.id, status=game.status,
                             listed_at=datetime.now(timezone.utc).replace(tzinfo=None), **additions,
                completion_source=completion_source or ('unknown' if game.status == 'completed' else None)))
        summary.games.append(result_game(work, entry.status if entry else game.status, additions, existing=entry is not None))
    if any(not game.existing for game in summary.games):
        await list_categories.restore_populated(db, user_id)
    await db.commit()
    return summary
