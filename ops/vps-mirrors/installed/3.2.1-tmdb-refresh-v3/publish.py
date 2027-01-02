# The beta catalogue may have a broader previously verified TMDB payload.
# Update these fields only where already held and returned in this same response.
EXTRA={'budget','homepage','imdb_id','revenue','softcore','tagline','video',
   'created_by','in_production','languages','number_of_episodes','number_of_seasons','type'}
def selected(data):
    return {k:v for k,v in data.items() if k not in EXTRA}
"""Beta publication through the standard catalogue transaction."""
import asyncio,hashlib,json,sys
from datetime import datetime,timezone
from sqlalchemy import select,text
from core.catalogue import IdentityConflict,ingest_document
from core.catalogue_normalize import normalize_tmdb
from models.catalogue import MetadataSnapshot,CatalogueIdentity
from db import AsyncSessionLocal,engine

def fingerprint(value):
    return hashlib.sha256(json.dumps(value,ensure_ascii=False,sort_keys=True,separators=(',',':'),allow_nan=False).encode()).hexdigest()

async def apply(session,item):
    kind,native,raw=item['kind'],str(item['native']),item['raw']
    observed=datetime.fromtimestamp(item['observed'],timezone.utc).replace(tzinfo=None)
    observed=observed.replace(microsecond=observed.microsecond//1000*1000)
    expires=datetime.fromtimestamp(item['expires'],timezone.utc).replace(tzinfo=None)
    now=datetime.now(timezone.utc).replace(tzinfo=None)
    if kind not in ('movie','series') or str(raw.get('id'))!=native or fingerprint(selected(raw))!=item['digest'] or not observed<=now<expires:
        raise ValueError('bad observation')
    if item['prior']=='new':
        from core.catalogue import write_lock
        if raw.get('adult') is not False or kind=='movie' and raw.get('video') is not False:return 'excluded'
        if not (raw.get('popularity',0)>=1 or raw.get('vote_count',0)>=250):return 'outside'
        async with session.begin() as db:
            await db.execute(text("SET LOCAL lock_timeout='800ms'"))
            await db.execute(text("SET LOCAL statement_timeout='10s'"))
            await write_lock(db)
            snapshot=await db.scalar(select(MetadataSnapshot).where(MetadataSnapshot.provider=='tmdb',
                MetadataSnapshot.kind==kind,MetadataSnapshot.external_id==native).with_for_update())
            if snapshot:
                if (snapshot.fetched_at==observed and snapshot.payload==raw and not snapshot.lease_token
                    and snapshot.coverage.get('mirror_projection_digest')==item['digest'] and snapshot.entity_id
                    and snapshot.entity_id==await db.scalar(select(CatalogueIdentity.entity_id).where(
                    CatalogueIdentity.namespace=='tmdb.'+kind,CatalogueIdentity.external_id==native))):return 'replay'
                return 'existing'
            doc=normalize_tmdb(raw,kind)
            for identity in doc['work']['identities']:
                if identity['namespace']=='tmdb.'+kind:continue
                match=await db.scalar(select(CatalogueIdentity.entity_id).where(CatalogueIdentity.namespace==identity['namespace'],
                     CatalogueIdentity.external_id==str(identity['external_id'])))
                if match is not None and await db.scalar(select(CatalogueIdentity.entity_id).where(
                    CatalogueIdentity.entity_id==match,CatalogueIdentity.namespace=='tmdb.'+kind,
                    CatalogueIdentity.external_id!=native).limit(1)) is not None:return 'conflict'
            entity=await ingest_document(db,doc,'tmdb')
            db.add(MetadataSnapshot(provider='tmdb',kind=kind,external_id=native,entity_id=entity.id,
                fetched_at=observed,expires_at=expires,payload=raw,coverage={**doc['coverage'],
                'mirror_projection_digest':item['digest'],'mirror_projection':True}))
            return 'admitted'
    async with session.begin() as db:
        await db.execute(text("SET LOCAL lock_timeout='750ms'"))
        await db.execute(text("SET LOCAL statement_timeout='10s'"))
        snapshot=await db.scalar(select(MetadataSnapshot).where(MetadataSnapshot.provider=='tmdb',
            MetadataSnapshot.kind==kind,MetadataSnapshot.external_id==native).with_for_update())
        if not snapshot or not (snapshot.coverage or {}).get('mirror_projection'):
            return 'unverified'
        if snapshot.lease_token or snapshot.error_code:return 'leased'
        work=await db.scalar(select(CatalogueIdentity.entity_id).where(
            CatalogueIdentity.namespace=='tmdb.'+kind,CatalogueIdentity.external_id==native))
        if not work or snapshot.entity_id!=work:return 'binding'
        if snapshot.fetched_at>observed:return 'newer'
        previous=snapshot.payload
        old=fingerprint(selected(previous))
        raw={k:v for k,v in raw.items() if k not in EXTRA or k in previous}
        if snapshot.fetched_at==observed:
            return 'replay' if raw==previous else 'collision'
        if old!=item['prior']:return 'diverged'
        if 'prior_observed' in item and abs(snapshot.fetched_at.replace(tzinfo=timezone.utc).timestamp()-item['prior_observed'])>.0001:return 'diverged'
        if set(previous)-set(raw):return 'narrower'
        for key in ('tvdb_id','imdb_id'):
            before=(previous.get('external_ids') or {}).get(key)
            after=raw['external_ids'].get(key)
            if before and before!=after:return 'link_review'
        if previous.get('genres') and not raw.get('genres'):return 'category_review'
        changed=raw!=previous
        if changed:
            doc=normalize_tmdb(raw,kind)
            entity=await ingest_document(db,doc,'tmdb')
            if entity.id!=work:raise IdentityConflict('binding changed')
            snapshot.payload=raw
            snapshot.coverage={**doc['coverage'],'mirror_projection_digest':item['digest'],'mirror_projection':True}
        snapshot.fetched_at=observed
        snapshot.expires_at=expires
        return 'updated' if changed else 'renewed'
async def main():
    async with engine.connect() as conn:
        if await conn.scalar(text('select current_database()'))!='anylist_preview_beta':raise ValueError('wrong deployment')
    for line in sys.stdin:
        item=json.loads(line)
        try:
            outcome=await apply(AsyncSessionLocal,item)
        except IdentityConflict:outcome='conflict'
        except Exception as exc:outcome=type(exc).__name__
        print(json.dumps(outcome),flush=True)
    await engine.dispose()
if __name__=='__main__':asyncio.run(main())
