"""Batch TMDB episode publication without changing canonical IDs or private facts."""
from sqlalchemy import cast, column, delete, or_, select, values as sql_values
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.orm.attributes import set_committed_value
from sqlalchemy.orm.util import identity_key

from models import Media
from models.base import MediaType
from models.episode_order import EpisodeOrderMapping, ShowEpisodePosition

METADATA_FIELDS = ('title', 'overview', 'poster_path', 'release_date', 'runtime')


async def reconcile_native_episodes(db, show, provider, fetched, previous_ids):
    """Publish complete membership while preserving the local episode behind each native ID."""
    identity = getattr(Media, f'{provider}_id')
    native_ids = {row['id'] for _, row in fetched}
    positions = {(season, row['episode_number']) for season, row in fetched}
    if len(native_ids) != len(fetched) or len(positions) != len(fetched):
        raise ValueError('The provider returned duplicate episode identities or positions')
    previous_ids = set(previous_ids)
    rows = (await db.scalars(select(Media).where(Media.media_type == MediaType.episode,
        or_(Media.show_id == show.id, identity.in_(native_ids))).order_by(Media.id).with_for_update())).all()
    by_id, by_position = {}, {}
    for row in rows:
        native_id = getattr(row, identity.key)
        if native_id in native_ids:
            if row.show_id != show.id or native_id in by_id:
                raise ValueError('Episode identity belongs to a different or ambiguous local record')
            by_id[native_id] = row
        if row.show_id == show.id and row.season_number is not None:
            by_position.setdefault((row.season_number, row.episode_number), []).append(row)

    removed_tmdb = set()
    for row in rows:
        native_id = getattr(row, identity.key)
        if row.show_id == show.id and row.season_number is not None and native_id in previous_ids - native_ids:
            row.tmdb_data = {**(row.tmdb_data or {}), 'tracking_last_native_position':
                             [row.season_number, row.episode_number]}
            row.season_number = row.episode_number = None
            if row.tmdb_id:
                removed_tmdb.add(row.tmdb_id)

    moved_tmdb = {}
    for season, data in fetched:
        number = data['episode_number']
        native_id = data['id']
        row = by_id.get(native_id)
        occupants = [ep for ep in by_position.get((season, number), ()) if ep.season_number is not None]
        if row is None:
            placeholders = [ep for ep in occupants if getattr(ep, identity.key) is None]
            if len(placeholders) > 1:
                raise ValueError('Episode position matches multiple unverified records')
            if placeholders:
                row = placeholders[0]
            else:
                row = Media(show_id=show.id, media_type=MediaType.episode,
                            title=data.get('name') or f'Episode {number}')
                db.add(row)
        if any(ep is not row and getattr(ep, identity.key) not in native_ids for ep in occupants):
            raise ValueError('Episode position would replace an unverified local identity')
        if provider == 'tmdb' and row.tmdb_id and (row.season_number, row.episode_number) != (season, number):
            moved_tmdb[row.tmdb_id] = (season, number)
        setattr(row, identity.key, native_id)
        row.season_number, row.episode_number = season, number
        if 'tracking_last_native_position' in (row.tmdb_data or {}):
            row.tmdb_data = {key: value for key, value in row.tmdb_data.items() if key != 'tracking_last_native_position'}
        row.title = data.get('name') or row.title
        row.overview = data.get('overview') or row.overview
        row.poster_path = data.get('still_path') or row.poster_path
        row.release_date = data.get('air_date') or None
        if type(data.get('runtime')) is int and data['runtime'] > 0:
            row.runtime = data['runtime']
    await db.flush()
    if show.tmdb_id and (moved_tmdb or removed_tmdb):
        await _reconcile_tmdb_positions(db, show.tmdb_id, moved_tmdb, removed_tmdb)


async def _reconcile_tmdb_positions(db, show_id, moves, removals):
    """Move denormalized canonical positions without replacing the alternate display positions."""
    for table in (ShowEpisodePosition, EpisodeOrderMapping):
        removed = table.tmdb_episode_id.in_(removals)
        affected = table.tmdb_episode_id.in_(moves)
        if table is ShowEpisodePosition:
            await db.execute(delete(table).where(table.series_tmdb_id == show_id, removed))
            for row in await db.scalars(select(table).where(table.series_tmdb_id == show_id, affected)):
                row.tmdb_season_number, row.tmdb_episode_number = moves[row.tmdb_episode_id]
            continue
        # A swap can collide with the position uniqueness check during an UPDATE.
        # Replace just the affected map rows in the same transaction.
        mappings = (await db.execute(delete(table).where(table.series_tmdb_id == show_id,
            or_(affected, removed)).returning(*table.__table__.c))).mappings().all()
        changes = []
        for row in mappings:
            if position := moves.get(row['tmdb_episode_id']):
                changes.append({**row, 'tmdb_season_number': position[0], 'tmdb_episode_number': position[1]})
        if changes:
            await db.execute(insert(table), changes)


async def persist_tmdb_episodes(db, show_id, fetched):
    ids = [data['id'] for _, data in fetched]
    positions = [(number, data['episode_number']) for number, data in fetched]
    if len(set(ids)) != len(ids) or len(set(positions)) != len(positions):
        raise ValueError('The provider returned duplicate episode identities or positions')
    await db.flush()
    fields = (Media.id, Media.tmdb_id, Media.show_id, Media.season_number, Media.episode_number,
        Media.title, Media.overview, Media.poster_path, Media.release_date, Media.runtime)

    async def existing(natives):
        return (await db.execute(select(*fields).where(Media.media_type == MediaType.episode,
            Media.tmdb_id.in_(natives)).order_by(Media.id).with_for_update())).mappings().all()

    def validate(episode, number, data):
        if (episode['show_id'], episode['season_number'], episode['episode_number']) != (show_id, number, data['episode_number']):
            raise ValueError('Episode numbering changed; existing watch history was preserved')

    # Bounded groups also keep large long-running series below parameter limits.
    for offset in range(0, len(fetched), 250):
        batch = fetched[offset:offset + 250]
        by_id = {episode['tmdb_id']: episode for episode in await existing([data['id'] for _, data in batch])}
        for number, data in batch:
            if data['id'] in by_id:
                validate(by_id[data['id']], number, data)
        missing = [(number, data) for number, data in batch if data['id'] not in by_id]
        created = set()
        if missing:
            values = [dict(tmdb_id=data['id'], media_type=MediaType.episode, show_id=show_id,
                season_number=number, episode_number=data['episode_number'],
                title=data.get('name') or f'Episode {data["episode_number"]}',
                overview=data.get('overview') or None, poster_path=data.get('still_path') or None,
                release_date=data.get('air_date'), runtime=data.get('runtime') if type(data.get('runtime')) is int
                    and data['runtime'] > 0 else None) for number, data in missing]
            statement = insert(Media).values(values).on_conflict_do_nothing(
                index_elements=[Media.tmdb_id, Media.media_type], index_where=Media.tmdb_id.is_not(None))
            created = set(await db.scalars(statement.returning(Media.tmdb_id)))
            # An importer/webhook may have won an insert since the first read.
            raced = [data['id'] for _, data in missing if data['id'] not in created]
            if raced:
                by_id.update({episode['tmdb_id']: episode for episode in await existing(raced)})
        updates = []
        for number, data in batch:
            if data['id'] in created:
                continue
            episode = by_id[data['id']]
            validate(episode, number, data)
            values = dict(title=data.get('name') or episode['title'],
                overview=data.get('overview') or episode['overview'],
                poster_path=data.get('still_path') or episode['poster_path'], release_date=data.get('air_date'),
                runtime=data['runtime'] if type(data.get('runtime')) is int and data['runtime'] > 0 else episode['runtime'])
            if any(value != episode[field] for field, value in values.items()):
                updates.append({'episode_row_id': episode['id'], **values})
        if updates:
            table = Media.__table__
            changes = sql_values(column('episode_row_id', table.c.id.type),
                *(column(field, table.c[field].type) for field in METADATA_FIELDS)).data([
                    (row['episode_row_id'], *(row[field] for field in METADATA_FIELDS)) for row in updates
                ]).alias('episode_changes')
            await db.execute(table.update().where(table.c.id == changes.c.episode_row_id)
                .values(**{field: cast(changes.c[field], table.c[field].type) for field in METADATA_FIELDS}))
            # Keep already-held ORM references usable, including unrelated
            # identities/evidence; the focused SQL read never expires those.
            for row in updates:
                held = db.identity_map.get(identity_key(Media, row['episode_row_id']))
                if held is not None:
                    for field in METADATA_FIELDS:
                        set_committed_value(held, field, row[field])
                    db.expire(held, ['updated_at'])
