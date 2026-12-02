"""Verified playable children, with bounded metadata and viewer-only state."""
from fastapi import HTTPException
from datetime import datetime,timezone
from sqlalchemy import case,func,select,or_
from sqlalchemy.orm import aliased

from core.game_tracking import work,states
from core.game_types import capabilities,NONPLAYABLE_DLC_NAME
from models.catalogue import CatalogueEntity,CatalogueRelationship,MetadataSnapshot

DLC_PAGE_SIZE = 24


def eligible_children(work_id):
    """Canonical playable-child membership shared by detail hints and paging."""
    other=aliased(CatalogueRelationship)
    kind=CatalogueEntity.attributes['game_class'].astext
    # A relation field alone is not enough: IGDB dlcs can contain packs. Match
    # the child's explicit type and require one unambiguous base relationship.
    unique_base=select(func.count(func.distinct(other.target_id))).where(
        other.source_id==CatalogueEntity.id,other.relation==kind,
        other.attributes['source_active'].astext.is_distinct_from('false')).correlate(CatalogueEntity).scalar_subquery()
    eligible=select(CatalogueEntity.id).join(CatalogueRelationship,CatalogueRelationship.source_id==CatalogueEntity.id).where(
        CatalogueEntity.kind=='game',kind.in_(('expansion','dlc')),
        or_(kind=='expansion',CatalogueEntity.name.op('!~*')(NONPLAYABLE_DLC_NAME)),
        CatalogueRelationship.target_id==work_id,CatalogueRelationship.relation==kind,
        CatalogueRelationship.attributes['source_active'].astext.is_distinct_from('false'),
        unique_base==1).distinct().subquery()
    return eligible


async def has_children(db,work):
    if not capabilities(work.attributes).independent:
        return False
    eligible=eligible_children(work.id)
    return bool(await db.scalar(select(select(eligible.c.id).exists())))


async def child_cards(db,base,*,offset=0,limit=DLC_PAGE_SIZE):
    if not capabilities(base.attributes).independent:
        return {'results':[],'has_more':False,'offset':offset,'limit':limit}
    eligible=eligible_children(base.id)
    kind=CatalogueEntity.attributes['game_class'].astext
    release=CatalogueEntity.attributes['release_date'].astext
    rows=(await db.execute(select(CatalogueEntity.id,CatalogueEntity.name,CatalogueEntity.image_url,
        CatalogueEntity.description,release.label('release_date'),kind.label('game_class'))
        .where(CatalogueEntity.id.in_(select(eligible.c.id))).order_by(
            case((kind=='expansion',0),else_=1),release.asc().nullslast(),CatalogueEntity.id)
        .offset(offset).limit(limit+1))).all()
    return {'results':[{'id':row.id,'type':'game','subject':{'kind':'game','catalogue_id':row.id},
        'title':row.name,'poster':row.image_url,'overview':row.description,'release_date':row.release_date,
        'game_class':row.game_class,'base_work_id':base.id} for row in rows[:limit]],
        'has_more':len(rows)>limit,'offset':offset,'limit':limit}


def with_child_states(page, personal):
    results=[]
    for row in page['results']:
        state=personal.get(row['id'])
        if state is None:
            results.append(row)
            continue
        state=state.model_copy(update={'base_work_id':row['base_work_id']})
        data=state.model_dump(mode='json')
        results.append({**row,'game_state':data,'entry':data if state.listed else None})
    return {**page,'results':results}


async def children(db,work_id,user_id,*,offset=0,limit=DLC_PAGE_SIZE):
    base=await work(db,work_id)
    if not capabilities(base.attributes).independent:
        raise HTTPException(422,'An independently playable base game is required')
    eligible=eligible_children(work_id)
    total=await db.scalar(select(func.count()).select_from(eligible))
    complete=bool(await db.scalar(select(MetadataSnapshot.id).where(MetadataSnapshot.entity_id==work_id,
        MetadataSnapshot.provider=='igdb',MetadataSnapshot.kind=='game',
        MetadataSnapshot.error_code.is_(None),MetadataSnapshot.expires_at>datetime.now(timezone.utc).replace(tzinfo=None),
        MetadataSnapshot.coverage['children_complete'].as_boolean().is_(True)).limit(1)))
    page=await child_cards(db,base,offset=offset,limit=limit)
    personal={state.subject.catalogue_id:state for state in await states(db,user_id,[row['id'] for row in page['results']])}
    return {**with_child_states(page,personal),'total':total,'coverage':'complete' if complete else 'unknown'}
