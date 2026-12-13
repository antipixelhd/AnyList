"""Shared TMDB season snapshots. Only return the requested person's rows to the app."""

from collections import defaultdict
from datetime import datetime, timezone

from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert

from models.catalogue import MetadataSnapshot as Snapshot

SEASON = 'episode_season'
INDEX = 'episode_season_index'
CURSOR = 'episode_season_cursor'


def lookup(kind, keys):
    return (Snapshot.provider == 'tmdb', Snapshot.kind == kind, Snapshot.external_id.in_(keys))


def manifest(series):
    result = {}
    for item in series['seasons']:
        number, native = item['season_number'], item['id']
        if type(number) is not int or number < 0 or type(native) is not int or native <= 0 or number in result:
            raise ValueError('Invalid season identity')
        result[number] = native
    return result


def season_record(series_id, number, native, data, day=None):
    if (data.get('id') != native or data.get('season_number') != number
            or not isinstance(data.get('episodes'), list)):
        raise ValueError('Season identity or episode list missing')
    by_person = defaultdict(list)
    seen = set()
    for episode in data['episodes']:
        # Some TMDB seasons contain episodes from another series (e.g. both
        # Top Gear series). Keep the source, never project those people's jobs.
        if episode.get('show_id', series_id) != series_id or episode.get('season_number', number) != number:
            continue
        ep = episode.get('episode_number')
        if type(ep) is not int or ep < 0 or ep in seen or not isinstance(episode.get('crew'), list):
            raise ValueError('Incomplete episode')
        seen.add(ep)
        jobs = defaultdict(set)
        for member in episode['crew']:
            person, job = member.get('id'), member.get('job')
            # Keep anonymous credits in the source, as the live view does.
            if type(person) is not int or not isinstance(job, str):
                continue
            jobs[str(person)].add(job)
        for person, roles in jobs.items():
            by_person[person].append([ep, episode.get('name') or '', sorted(roles)])
    return dict(provider='tmdb', kind=SEASON, external_id=f'{series_id}:{number}',
                payload={'season': data, 'by_person': dict(by_person)},
                coverage={'id': native, 'episodes': len(seen), 'day': day,
                          'foreign_episodes': len(data['episodes']) - len(seen)},
                fetched_at=datetime.now(timezone.utc).replace(tzinfo=None))


async def publish(db, records):
    if records:
        statement = insert(Snapshot).values(records)
        await db.execute(statement.on_conflict_do_update(constraint='uq_catalogue_snapshot',
            set_={field: getattr(statement.excluded, field) for field in ('payload', 'coverage', 'fetched_at')}))


async def series_header(db, native):
    data = Snapshot.payload
    fields = ('id', 'adult', 'genres', 'original_language', 'origin_country', 'production_countries', 'seasons')
    row = (await db.execute(select(*(data[k] for k in fields), Snapshot.fetched_at).where(
        *lookup('series', [str(native)]), Snapshot.entity_id.is_not(None)))).first()
    if not row:
        return None
    show = dict(zip(fields, row))
    if show['id'] != native or type(show['adult']) is not bool or not isinstance(show['genres'], list):
        return None
    query = select(Snapshot.payload).where(*lookup(INDEX, [str(native)]))
    if row[-1]:
        query = query.where(Snapshot.fetched_at >= row[-1])
    index = await db.scalar(query)
    if index is not None:
        show['adult'] = show['adult'] or index['adult']
        show['seasons'] = index['seasons']
    try:
        manifest(show)
    except (ValueError, KeyError, TypeError):
        return None
    return show


async def person_rows(db, native, seasons, person):
    keys = {f'{native}:{n}': n for n in seasons if seasons[n]}
    if not keys:
        return {}
    # An absent person on a validated season is a known empty result.
    query = select(Snapshot.external_id, Snapshot.coverage['id'], Snapshot.payload['by_person'][str(person)]
                   ).where(*lookup(SEASON, list(keys)), Snapshot.payload.has_key('by_person'))
    return {keys[key]: rows or [] for key, identity, rows in await db.execute(query)
            if identity == seasons[keys[key]]}

