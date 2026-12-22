"""Optional, cached edition associations; identities and private tracking stay separate."""
from datetime import datetime, timedelta, timezone

from sqlalchemy import Integer, and_, case, column, func, or_, select
from sqlalchemy.dialects.postgresql import JSONB, aggregate_order_by
from sqlalchemy.orm import aliased

from core import catalogue
from core.catalogue_normalize import entity, image
from core.catalogue_providers import CatalogueProviders, ProviderHTTP, ProviderError
from core.game_source_cache import GameSourceCache, SCHEMA_VERSION
from core.game_types import EDITION_FIELDS as KINDS, MOBILE_NAMES, MOBILE_PLATFORMS, igdb_game_class, mobile_only
from core.game_release_dates import game_release
from models.catalogue import CatalogueEntity, CatalogueIdentity, CatalogueRelationship, MetadataSnapshot

FIELDS='id,name,first_release_date,game_type.type,version_parent,parent_game.id,platforms.id,cover.url'
QUERY_FIELDS='id,name,first_release_date,'+','.join(f'{field}.{part}' for field in KINDS for part in FIELDS.split(','))


def candidates(raw,stamp=None):
    """An explicit relationship plus two known release dates; unknown is not newer."""
    stamp=stamp or datetime.now(timezone.utc).timestamp()
    released=raw.get('first_release_date')
    if type(released) is not int:return []
    result={}
    for field,kind in KINDS.items():
        for row in raw.get(field) or []:
            if not isinstance(row,dict):continue
            native=row.get('id');day=row.get('first_release_date')
            if (type(native) is not int or native<=0 or native==raw.get('id') or not isinstance(row.get('name'),str) or not row['name'].strip()
                or type(day) is not int or not released<day<=stamp or row.get('version_parent')
                or igdb_game_class(row)!=kind or mobile_only(row)):continue
            parent=row.get('parent_game')
            if parent and (not isinstance(parent,dict) or parent.get('id')!=raw['id']):continue
            result[native]={'native':str(native),'name':row['name'],'year':datetime.fromtimestamp(day,timezone.utc).year,'released_at':day,'kind':kind,'poster':image(row.get('cover'))}
    return sorted(result.values(),key=lambda row:(-row['year'],int(row['native'])))


async def project(db, work_id, values):
    editions = []
    if values:
        rows = (await db.execute(select(CatalogueEntity.id, CatalogueEntity.name, CatalogueEntity.image_url,
            CatalogueIdentity.external_id).join(CatalogueIdentity, CatalogueIdentity.entity_id == CatalogueEntity.id)
            .where(CatalogueIdentity.namespace == 'igdb.game',
                   CatalogueIdentity.external_id.in_([row['native'] for row in values])))).all()
        known = {native: {'id': identifier, 'title': title, 'poster': poster}
                 for identifier, title, poster, native in rows if identifier != work_id}
        editions = [{**known[row['native']], 'year': row['year']} for row in values if row['native'] in known]
    return {'editions': editions, 'status': {'state': 'ready'}}


def observed_edition_rows(native, stamp):
    return select(MetadataSnapshot.payload['rows'].label('rows')).where(
        MetadataSnapshot.provider == 'igdb', MetadataSnapshot.kind == 'game_newer_editions',
        MetadataSnapshot.external_id == f'{SCHEMA_VERSION}:' + native,
        MetadataSnapshot.fetched_at.is_not(None), MetadataSnapshot.expires_at > stamp,
        MetadataSnapshot.error_code.is_(None))


def local_edition_cards(native, *bindings):
    """Correlate to the original work. Both overview and standalone reads use this projection."""
    edge = aliased(CatalogueRelationship)
    child = aliased(CatalogueEntity)
    attrs = child.attributes
    kind = attrs['game_class'].astext
    parent = func.coalesce(attrs['igdb_parent_game'].astext,
                           attrs['igdb_edition_sources']['parent_igdb_id'].astext)
    base_day = func.coalesce(CatalogueEntity.attributes['igdb_first_release_day'].astext,
                             edge.attributes['original_day'].astext, CatalogueEntity.attributes['release_date'].astext)
    day = func.coalesce(attrs['igdb_first_release_day'].astext, edge.attributes['edition_day'].astext, attrs['release_date'].astext)
    # Historical rows may predate the materialized mobile-only flag.
    platforms = attrs['platforms']
    items = func.jsonb_array_elements(case((func.jsonb_typeof(platforms) == 'array', platforms),
                                           else_=func.jsonb_build_array())).table_valued(column('value', JSONB))
    platform = items.c.value
    phone = or_(func.replace(func.coalesce(platform['id'].astext, ''), 'igdb.platform:', '').in_(sorted(MOBILE_PLATFORMS)),
                func.lower(func.coalesce(platform['name'].astext, '')).in_(sorted(MOBILE_NAMES)))
    phones_only = select(func.bool_and(phone)).select_from(items).correlate(child).scalar_subquery()
    exact = r'^[0-9]{4}-(0[1-9]|1[0-2])-(0[1-9]|[12][0-9]|3[01])$'
    # Older captures can contain both a typed relationship and a cached version.
    # An explicit parent takes precedence over contradictory legacy edges.
    other = aliased(CatalogueRelationship)
    conflict = select(other.id).where(
        other.provider == 'igdb', other.source_id == child.id,
        other.target_id != CatalogueEntity.id,
        other.attributes['source_active'].astext.is_distinct_from('false'),
        or_(other.relation == kind, and_(other.relation == 'version',
            other.attributes['edition_type'].astext == kind)),
    ).correlate(child, CatalogueEntity).exists()
    rows = select(child.id, child.name, child.image_url,
                  func.left(day, 4).cast(Integer).label('year')).select_from(edge).join(
        child, child.id == edge.source_id).where(
        edge.target_id == CatalogueEntity.id, edge.provider == 'igdb',
        edge.relation.in_(('version', 'remake', 'remaster')),
        edge.attributes['source_active'].astext.is_distinct_from('false'),
        or_(edge.relation == kind, and_(edge.relation == 'version',
            func.coalesce(edge.attributes['edition_type'].astext, kind) == kind)),
        child.kind == 'game', child.id != CatalogueEntity.id, kind.in_(tuple(KINDS.values())),
        attrs['mobile_only'].astext.is_distinct_from('true'), phones_only.is_not(True),
        attrs['version_parent'].astext.is_(None),
        or_(parent == native, and_(parent.is_(None), ~conflict)),
        base_day.op('~')(exact), day.op('~')(exact), day > base_day,
        day <= func.to_char(func.timezone('UTC', func.now()), 'YYYY-MM-DD'),
    ).distinct(child.id).order_by(child.id, edge.attributes['edition_day'].astext.desc().nulls_last(),
                                  edge.id).correlate(CatalogueEntity, *bindings).subquery()
    card = func.jsonb_build_object('id', rows.c.id, 'title', rows.c.name,
                                   'poster', rows.c.image_url, 'year', rows.c.year)
    return select(func.jsonb_agg(aggregate_order_by(card, rows.c.year.desc(), rows.c.id))).scalar_subquery()


class GameEditions:
    def __init__(self,sessions,providers=None):
        self.sessions=sessions
        self.providers=providers or CatalogueProviders(ProviderHTTP(session_factory=sessions))
        self.cache=GameSourceCache(sessions)

    async def read(self,work_id):
        from core.game_metadata import native_id
        from core.local_authority import is_local
        async with self.sessions() as db:
            work=await db.get(CatalogueEntity,work_id)
            native=await native_id(db,work) if work else None
            if is_local('igdb'):
                if not work or not native:
                    return {'editions':[],'status':{'state':'ready'}}
                editions = await db.scalar(select(local_edition_cards(native)).select_from(
                    CatalogueEntity).where(CatalogueEntity.id == work_id))
                return {'editions': editions or [], 'status': {'state': 'ready'}}
        if not native:return {'editions':[],'status':{'state':'ready'}}
        async def load():
            rows=await self.providers.igdb('games',f'fields {QUERY_FIELDS}; where id={int(native)}; limit 1;')
            if len(rows)!=1 or type(rows[0].get('id')) is not int or rows[0]['id']!=int(native):raise ProviderError('bad_response')
            values=candidates(rows[0])
            async with self.sessions() as db:
                await catalogue.write_lock(db)
                original=await db.get(CatalogueEntity,work_id)
                if not original or await native_id(db,original)!=native:raise ProviderError('identity_conflict')
                for value in values:
                    target=await catalogue.upsert_entity(db,entity('game','igdb.game',{'id':int(value['native']),'name':value['name']},artwork=value.get('poster'),
                        attributes={'game_class':value['kind'],'igdb_id':value['native'],**game_release({'first_release_date':value['released_at']})}),'igdb')
                    if target.id==work_id:continue
                    # A version association is not a provider identity or progress target.
                    await catalogue.upsert(db,CatalogueRelationship,{'source_id':target.id,'target_id':work_id,
                        'relation':'version','provider':'igdb','attributes':{'edition_type':value['kind'],'source_active':True}},
                        ['source_id','target_id','relation','provider'])
                await db.commit()
            return {'rows':values}
        cached=await self.cache.get('igdb','game_newer_editions',native,load,ttl=timedelta(days=7),max_stale=timedelta(days=14))
        values=cached['data']['rows']
        async with self.sessions() as db:
            return await project(db, work_id, values)
