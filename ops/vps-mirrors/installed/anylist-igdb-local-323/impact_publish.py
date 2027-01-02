"""Materialized IGDB impact publisher with 3.2.5 rebuild budgets and 3.2.6 recommendation/collection reconciliation.

No provider HTTP calls, no game creation (admit.py owns creation), no IMDb dispatch.
Rebuilds only already-materialized read_model_documents within per-pass CPU/count budgets;
over-budget documents remain stale for coalesced next-demand rebuild while retaining safe content.
Privacy restrictions and confirmed removals take effect immediately at delivery.
"""
import asyncio,json,sqlite3,sys,time
try:
    import fcntl
except ImportError:  # pragma: no cover - Windows test environments
    fcntl = None
from collections import Counter
from contextlib import closing
from datetime import timezone
from core.game_release_dates import game_release, KEYS as RELEASE_KEYS
from sqlalchemy import select,text
from sqlalchemy.exc import DBAPIError
from core import catalogue,game_public_detail,game_read_model,ram_warmer,related_read_model
from core.headroom import headroom_gate
from core.game_content import erotic_game
from core.game_types import capabilities,igdb_game_class,mobile_only,playable_child
from core.read_models import read_document
from db import AsyncSessionLocal,engine
from edges import HOME,INDEX,MIRROR,signature
from local import dump,setup as setup_local
from models.catalogue import (CatalogueEntity as E,CatalogueIdentity as I,
                              CatalogueRelationship as R,MetadataSnapshot as S)
from projection import ranked,value_ok
from publish import SCALARS

IMPACT_KIND='igdb_local_impact'
NON_BLOCKING={'new_game_hold','verify_cover','verify_membership','omitted_fields','unknown_eligibility'}
CHILD_CLASSES={'dlc','expansion'}
_MAT_CHECK=text("""SELECT namespace, identity, variant, schema_version
    FROM read_model_documents
    WHERE namespace IN ('game_detail', 'game_related') AND identity = ANY(:ids)
      AND stale IS TRUE AND NOT deleted
    ORDER BY namespace, identity, variant""")
_DELETE_PUBLIC=text("""DELETE FROM read_model_documents
    WHERE namespace='game_detail' AND variant='public' AND identity = ANY(:ids)""")


class Superseded(Exception):
    pass


def waiting(c,kind,n):
    return any(c.execute('select 1 from '+t+' where endpoint=? and native=?',(kind,n)).fetchone()
               for t in ('work','source_change'))


def verified_cover(c,gid,cover_id):
    if not isinstance(cover_id,int) or cover_id<=0:
        return None,0
    row=c.execute("select data,blocked,stamp from observation where endpoint='covers' and native=?",(cover_id,)).fetchone()
    if not row or row[1] or waiting(c,'covers',cover_id):
        return None,0
    if c.execute("select 1 from unresolved where endpoint='covers' and native=?",(cover_id,)).fetchone():
        return None,0
    pic=json.loads(row[0])
    image_id=pic.get('image_id')
    if pic.get('game')==gid and value_ok('image_id',image_id):
        return f'https://images.igdb.com/igdb/image/upload/t_cover_big/{image_id}.jpg',int(row[2] or 0)
    return None,0


def snapshot_local(c,gid):
    imp=c.execute('select epoch from impact where game=?',(gid,)).fetchone()
    if not imp:
        return None
    epoch=imp[0]
    if waiting(c,'games',gid):
        return ('waiting',epoch,0,None)
    obs=c.execute("select revision,stamp,checksum,blocked,scope,data from observation where endpoint='games' and native=?",(gid,)).fetchone()
    if not obs:
        # Only unobserved games need a baseline lookup. The private worker
        # materializes the immutable reverse index once, including all covers.
        if c.execute("SELECT 1 FROM sqlite_temp_master WHERE name='impact_covers'").fetchone():
            covers=c.execute("SELECT cover FROM temp.impact_covers WHERE game=?",(gid,)).fetchall()
            cover_id=covers[0][0] if len(covers)==1 else None
        else:
            base=c.execute('select facts from baseline.games where id=?',(gid,)).fetchone()
            old=json.loads(base[0]) if base else {}
            cover_id=(old.get('cover') or {}).get('id') if isinstance(old.get('cover'),dict) else old.get('cover')
        cover_url,cover_stamp=verified_cover(c,gid,cover_id)
        if not cover_url:
            return ('noop',epoch,0,None)
        return ('cover_only',epoch,0,dict(cover_url=cover_url,cover_stamp=cover_stamp))
    rev,stamp,checksum,blocked,scope,raw_data=obs
    data=json.loads(raw_data)
    reasons={r[0] for r in c.execute("select reason from unresolved where endpoint='games' and native=?",(gid,))}
    blocking=reasons - NON_BLOCKING - ({'pending_removal'} if blocked else set())
    clocks=dict(c.execute("select field,stamp from field_time where endpoint='games' and native=?",(gid,)))
    former=[r[0] for r in c.execute('select name from former_name where native=? order by stamp,name',(gid,))]
    cover_url,cover_stamp=verified_cover(c,gid,data.get('cover'))
    return ('ready',epoch,rev,dict(
        stamp=int(stamp or 0),checksum=checksum,blocked=bool(blocked),scope=scope,
        data=data,reasons=sorted(reasons),blocking=sorted(blocking),clocks=clocks,former=former,
        cover_url=cover_url,cover_stamp=cover_stamp,
    ))


def release_patch(attrs, sources, protected, stamp):
    """A game timestamp alone establishes at most a year, never a launch day."""
    if type(stamp) is not int or abs(stamp) >= 2**62:
        return {}
    incoming = game_release({'first_release_date': stamp})
    year = incoming['release_date']
    if (not year or attrs.get('release_date_evidence') == 'release_dates'
            or any('attributes.' + k in protected or sources.get('attributes.' + k) not in (None, 'igdb')
                   for k in RELEASE_KEYS)):
        return {}
    # Preserve a more specific legacy date in the same year, too.
    if str(attrs.get('release_date') or '')[:4] == year:
        return {}
    return incoming


def same_parent(parent, parent_gid, child, kind, edges):
    """Only acknowledge a non-root when the exact, sole active edge already exists."""
    active = [(rel.target_id, rel.relation) for rel in edges
              if (rel.attributes or {}).get("source_active") is not False]
    return (parent is not None and parent.kind == "game" and parent.id != child.id
            and str(parent.attributes.get("igdb_id")) == str(parent_gid)
            and not parent.attributes.get("igdb_deleted") and parent.attributes.get("source_active") is not False
            and not parent.attributes.get("is_erotic") and not erotic_game(parent.attributes)
            and not mobile_only(parent.attributes) and active == [(parent.id, kind)])


async def verified_alias(db, entity, ident, info):
    if not info or info.get("blocked") or info.get("blocking"):
        return False
    parent = (info.get("data") or {}).get("version_parent")
    ref = (ident.evidence or {}).get("cross_reference") or {}
    if (type(parent) is not int or parent <= 0 or str(parent) != str(entity.attributes.get("igdb_id"))
            or ident.source != "igdb" or ref.get("namespace") != "igdb.game"
            or str(ref.get("external_id")) != str(parent)):
        return False
    primary = await catalogue.resolve_identity(db, "igdb.game", str(parent))
    return primary is not None and primary.entity_id == entity.id


async def prefilter_batch(factory, native_ids):
    """Resolve candidate IGDB IDs, live leases, and impact receipts in one read-only PG round-trip."""
    if not native_ids:
        return {}, {}, {}
    async with factory() as db:
        await headroom_gate.sample_pg_active(db)
        ident_rows = (await db.execute(
            select(
                I.external_id, E.id, E.kind, E.attributes, E.image_url,
                E.field_sources, E.protected_fields,
            )
            .join(E, E.id == I.entity_id)
            .where(I.namespace == 'igdb.game', I.external_id.in_(native_ids))
        )).all()
        ident_map = {}
        for ext_id, eid, ekind, attrs, img, sources, protected in ident_rows:
            # If duplicate bindings ever exist for one external_id, fall back to apply_one.
            if ext_id in ident_map:
                ident_map[ext_id] = None
            else:
                ident_map[ext_id] = (eid, ekind, attrs or {}, img, sources or {}, protected or [])
        live_rows = (await db.execute(
            select(S.external_id, S.entity_id, S.lease_token, S.fetched_at)
            .where(S.provider == 'igdb', S.kind == 'game', S.external_id.in_(native_ids))
        )).all()
        live_map = {ext_id: (eid, lease, fetched) for ext_id, eid, lease, fetched in live_rows}
        receipt_rows = (await db.execute(
            select(S.external_id, S.entity_id, S.coverage)
            .where(S.provider == 'igdb', S.kind == IMPACT_KIND, S.external_id.in_(native_ids))
        )).all()
        receipt_map = {ext_id: (eid, cov or {}) for ext_id, eid, cov in receipt_rows}
    return ident_map, live_map, receipt_map


def is_definitely_unchanged(gid, snap, ent_attrs, ent_image_url, ent_sources, ent_protected, live_fetched, prev_cov, now_ts):
    """Return True only when an observation is provably a no-op with zero DB writes needed."""
    kind, _epoch, _rev, info = snap
    protected = set(ent_protected or ())
    sources = ent_sources or {}
    prev_clocks = prev_cov.get('webhook_fields') or {}
    if kind == 'cover_only':
        url, cstamp = info['cover_url'], info['cover_stamp']
        return not (
            url and cstamp > max(prev_cov.get('cover_stamp', 0), live_fetched)
            and 'image_url' not in protected and sources.get('image_url') in ('igdb', None)
            and ent_image_url != url
        )
    if kind != 'ready':
        return False
    if info['blocked'] or info['blocking']:
        return False
    d = info['data']
    clocks = info['clocks']
    game_cls = igdb_game_class(d)
    attrs_check = {
        'game_class': game_cls,
        'platforms': [{'id': i} for i in d.get('platforms') or []],
        'themes': d.get('themes') or [],
    }
    if info['scope'] == 'excluded' or erotic_game(d) or (d.get('platforms') and mobile_only(attrs_check)):
        return False
    if game_cls in CHILD_CLASSES and not playable_child(attrs_check, d.get('name', '')):
        return False
    if info['former']:
        return False
    for key in SCALARS:
        if key in d and min(int(clocks.get(key, 0)), now_ts) > max(prev_clocks.get(key, 0), live_fetched):
            return False
    if 'first_release_date' in d and min(int(clocks.get('first_release_date', 0)), now_ts) > max(prev_clocks.get('first_release_date', 0), live_fetched):
        return False
    if info['cover_url'] and min(int(info['cover_stamp']), now_ts) > max(prev_cov.get('cover_stamp', 0), live_fetched):
        return False
    if game_cls != 'unknown' and 'game_type' in d and min(int(clocks.get('game_type', 0)), now_ts) > max(prev_clocks.get('game_type', 0), live_fetched):
        return False
    effective_cls = ent_attrs.get('game_class') or game_cls
    if effective_cls in CHILD_CLASSES:
        if d.get('parent_game') and min(int(clocks.get('parent_game', info['stamp'])), now_ts) > max(prev_clocks.get('parent_game', 0), live_fetched):
            return False
    elif prev_cov.get('parent') is not None:
        return False
    if isinstance(d.get('similar_games'), list) and min(int(clocks.get('similar_games', 0)), now_ts) > max(prev_clocks.get('similar_games', 0), live_fetched):
        return False
    if isinstance(d.get('collections'), list) and min(int(clocks.get('collections', 0)), now_ts) > max(prev_clocks.get('collections', 0), live_fetched):
        return False
    return True


async def apply_chunk(factory, c, chunk_items, *, allow_relation_fanout=True):
    """Group-commit micro-batch (up to 32 games/tx) for normal scalar/cover/release updates.

    Any item needing complex relationship/exclusion/review handling is returned in
    ``fallback`` for isolated single-game ``apply_one`` execution so edge-case
    semantics and rollback isolation remain 100% identical.
    """
    if not chunk_items:
        return [], set(), []
    natives = [str(gid) for gid, _, _ in chunk_items]
    outcomes = []
    affected_all = set()
    fallback = []
    now_ts = int(time.time())
    try:
        async with factory() as db, db.begin():
            await db.execute(text("SET LOCAL lock_timeout='900ms'"))
            await db.execute(text("SET LOCAL statement_timeout='10s'"))
            await catalogue.write_lock(db)

            ident_rows = (await db.execute(
                select(I.external_id, I.entity_id).where(I.namespace == 'igdb.game', I.external_id.in_(natives))
            )).all()
            ident_map = {}
            for ext_id, eid in ident_rows:
                ident_map[ext_id] = None if ext_id in ident_map else eid

            eids = sorted({eid for eid in ident_map.values() if eid is not None})
            entities = {
                e.id: e for e in (await db.scalars(
                    select(E).where(E.id.in_(eids)).order_by(E.id).with_for_update()
                ))
            } if eids else {}

            snaps_rows = list(await db.scalars(
                select(S).where(
                    S.provider == 'igdb',
                    S.kind.in_(('game', IMPACT_KIND)),
                    S.external_id.in_(natives),
                ).order_by(S.id).with_for_update()
            ))
            live_map = {}
            receipt_map = {}
            for s in snaps_rows:
                if s.kind == 'game':
                    live_map[s.external_id] = s
                else:
                    receipt_map[s.external_id] = s

            rels_by_src = {}
            if eids:
                for rel in await db.scalars(
                    select(R).where(
                        R.source_id.in_(eids), R.provider == 'igdb', R.relation.in_(CHILD_CLASSES)
                    ).order_by(R.id).with_for_update()
                ):
                    rels_by_src.setdefault(rel.source_id, []).append(rel)

            for gid, epoch, snap in chunk_items:
                if snapshot_local(c, gid) != snap:
                    outcomes.append((gid, snap[1], snap[2], 'superseded'))
                    continue
                kind, obs_epoch, rev, info = snap
                native = str(gid)
                eid = ident_map.get(native, False)
                if eid is False:
                    outcomes.append((gid, obs_epoch, rev, 'not_in_catalogue'))
                    continue
                if eid is None:
                    fallback.append((gid, epoch, snap))
                    continue
                entity = entities.get(eid)
                if not entity or entity.kind != 'game':
                    outcomes.append((gid, obs_epoch, rev, 'not_in_catalogue'))
                    continue
                if str((entity.attributes or {}).get('igdb_id') or native) != native:
                    fallback.append((gid, epoch, snap))
                    continue
                live = live_map.get(native)
                if live and (live.lease_token or (live.entity_id and live.entity_id != entity.id)):
                    outcomes.append((gid, obs_epoch, rev, 'active_foreground'))
                    continue
                live_fetched = live.fetched_at.replace(tzinfo=timezone.utc).timestamp() if live and live.fetched_at else 0
                receipt = receipt_map.get(native)
                if receipt and receipt.entity_id != entity.id:
                    outcomes.append((gid, obs_epoch, rev, 'identity_review'))
                    continue

                prev_cov = dict((receipt.coverage or {}) if receipt else {})
                prev_clocks = dict(prev_cov.get('webhook_fields') or {})
                protected = set(entity.protected_fields or [])
                sources = dict(entity.field_sources or {})
                active_rels = rels_by_src.get(entity.id, [])
                changed = False

                if kind == 'cover_only':
                    url, cstamp = info['cover_url'], info['cover_stamp']
                    if (url and cstamp > max(prev_cov.get('cover_stamp', 0), live_fetched)
                            and 'image_url' not in protected and sources.get('image_url') in ('igdb', None)
                            and entity.image_url != url):
                        catalogue.merge_fields(entity, {'image_url': url}, 'igdb')
                        prev_cov['cover_stamp'] = cstamp
                        changed = True
                        affected_all.add(entity.id)
                else:
                    d = info['data']
                    clocks = info['clocks']
                    game_cls = igdb_game_class(d)
                    attrs_check = {
                        'game_class': game_cls,
                        'platforms': [{'id': i} for i in d.get('platforms') or []],
                        'themes': d.get('themes') or [],
                    }
                    is_excluded = bool(info['scope'] == 'excluded' or erotic_game(d) or (d.get('platforms') and mobile_only(attrs_check)))
                    nonplayable_child = bool(game_cls in CHILD_CLASSES and not playable_child(attrs_check, d.get('name', '')))
                    effective_cls = (entity.attributes or {}).get('game_class') or game_cls
                    needs_rel_work = bool(
                        (effective_cls in CHILD_CLASSES and d.get('parent_game')
                         and min(int(clocks.get('parent_game', info['stamp'])), now_ts) > max(prev_clocks.get('parent_game', 0), live_fetched))
                        or (effective_cls not in CHILD_CLASSES and active_rels)
                        or (isinstance(d.get('similar_games'), list)
                            and min(int(clocks.get('similar_games', 0)), now_ts) > max(prev_clocks.get('similar_games', 0), live_fetched))
                        or (isinstance(d.get('collections'), list)
                            and min(int(clocks.get('collections', 0)), now_ts) > max(prev_clocks.get('collections', 0), live_fetched))
                    )
                    if info['blocked'] or is_excluded or nonplayable_child or info['blocking'] or needs_rel_work:
                        fallback.append((gid, epoch, snap))
                        continue

                    values = {'attributes': {}}
                    for key, dest in SCALARS.items():
                        if key not in d:
                            continue
                        stamp = min(int(clocks.get(key, 0)), now_ts)
                        if stamp <= max(prev_clocks.get(key, 0), live_fetched):
                            continue
                        if dest in protected or sources.get(dest) not in ('igdb', None):
                            continue
                        val = d[key]
                        if key in ('name', 'summary', 'slug') and (not isinstance(val, str) or not val.strip()):
                            continue
                        attr = dest.startswith('attributes.')
                        col = dest.split('.')[-1]
                        prev_val = (entity.attributes or {}).get(col) if attr else getattr(entity, col)
                        if prev_val != val:
                            if key == 'name' and isinstance(prev_val, str) and prev_val.strip():
                                existing_former = list((entity.attributes or {}).get('former_names') or [])
                                merged_former = list(dict.fromkeys([*existing_former, prev_val.strip(), *info['former']]))
                                merged_former = [n for n in merged_former if n.casefold() != val.strip().casefold()][:20]
                                values['attributes']['former_names'] = merged_former
                            if attr:
                                values['attributes'][col] = val
                            else:
                                values[col] = val
                        prev_clocks[key] = stamp
                    if info['former'] and 'former_names' not in values['attributes']:
                        curr_title = (values.get('name') or entity.name or '').strip().casefold()
                        existing_former = list((entity.attributes or {}).get('former_names') or [])
                        merged_former = list(dict.fromkeys([*existing_former, *info['former']]))
                        merged_former = [n for n in merged_former if n.casefold() != curr_title][:20]
                        if merged_former != existing_former:
                            values['attributes']['former_names'] = merged_former
                    if 'first_release_date' in d:
                        rd_stamp = min(int(clocks.get('first_release_date', 0)), now_ts)
                        if rd_stamp > max(prev_clocks.get('first_release_date', 0), live_fetched):
                            values['attributes'].update(release_patch(entity.attributes or {}, sources, protected, d['first_release_date']))
                            prev_clocks['first_release_date'] = rd_stamp
                    if info['cover_url']:
                        cstamp = min(int(info['cover_stamp']), now_ts)
                        if (cstamp > max(prev_cov.get('cover_stamp', 0), live_fetched)
                                and 'image_url' not in protected and sources.get('image_url') in ('igdb', None)):
                            if entity.image_url != info['cover_url']:
                                values['image_url'] = info['cover_url']
                            prev_cov['cover_stamp'] = cstamp
                    if game_cls != 'unknown' and 'game_type' in d:
                        gt_stamp = min(int(clocks.get('game_type', 0)), now_ts)
                        if (gt_stamp > max(prev_clocks.get('game_type', 0), live_fetched)
                                and 'attributes.game_class' not in protected
                                and sources.get('attributes.game_class') in ('igdb', None)):
                            if (entity.attributes or {}).get('game_class') != game_cls:
                                values['attributes']['game_class'] = game_cls
                            prev_clocks['game_type'] = gt_stamp
                    if values['attributes'] or len(values) > 1:
                        if not values['attributes']:
                            values.pop('attributes')
                        catalogue.merge_fields(entity, values, 'igdb')
                        changed = True
                        affected_all.add(entity.id)
                        for rel in active_rels:
                            if (rel.attributes or {}).get('source_active') is not False:
                                affected_all.add(rel.target_id)

                prev_cov['webhook_fields'] = prev_clocks
                if receipt is None:
                    receipt = S(provider='igdb', kind=IMPACT_KIND, external_id=native, entity_id=entity.id,
                                payload={'epoch': obs_epoch, 'revision': rev}, coverage=prev_cov)
                    db.add(receipt)
                    receipt_map[native] = receipt
                else:
                    receipt.payload = {'epoch': obs_epoch, 'revision': rev}
                    receipt.coverage = prev_cov
                outcomes.append((gid, obs_epoch, rev, 'updated' if changed else 'unchanged'))

            await db.flush()
        return outcomes, affected_all, fallback
    except (DBAPIError, Superseded, catalogue.IdentityConflict):
        # Isolate any lock/timeout/conflict by falling back to per-game apply_one.
        return [], set(), list(chunk_items)


async def apply_one(factory,c,gid,snap,write,*,allow_relation_fanout=True):
    kind,epoch,rev,info=snap
    native=str(gid)
    affected=set()
    purge_public=set()
    async with factory() as db,db.begin():
        await db.execute(text("SET LOCAL lock_timeout='900ms'"))
        await db.execute(text("SET LOCAL statement_timeout='10s'"))
        if write:
            await catalogue.write_lock(db)
        if snapshot_local(c,gid)!=snap:
            return 'superseded',set(),set()
        ident=await catalogue.resolve_identity(db,'igdb.game',native)
        if not ident:
            return 'not_in_catalogue',set(),set()
        entity=await db.scalar(select(E).where(E.id==ident.entity_id).with_for_update())
        if not entity or entity.kind!='game':
            return 'not_in_catalogue',set(),set()
        if str((entity.attributes or {}).get('igdb_id') or native)!=native:
            if await verified_alias(db, entity, ident, info):
                return 'version_alias',set(),set()
            return 'identity_review',set(),set()
        live=await db.scalar(select(S).where(S.provider=='igdb',S.kind=='game',S.external_id==native))
        if live and (live.lease_token or (live.entity_id and live.entity_id!=entity.id)):
            return 'active_foreground',set(),set()
        live_fetched=live.fetched_at.replace(tzinfo=timezone.utc).timestamp() if live and live.fetched_at else 0
        receipt=await db.scalar(select(S).where(S.provider=='igdb',S.kind==IMPACT_KIND,S.external_id==native).with_for_update())
        if receipt and receipt.entity_id!=entity.id:
            return 'identity_review',set(),set()
        prev_cov=dict((receipt.coverage or {}) if receipt else {})
        prev_clocks=dict(prev_cov.get('webhook_fields') or {})
        protected=set(entity.protected_fields or [])
        sources=dict(entity.field_sources or {})
        changed=False
        now_ts=int(time.time())

        if kind=='cover_only':
            url,cstamp=info['cover_url'],info['cover_stamp']
            if (url and cstamp>max(prev_cov.get('cover_stamp',0),live_fetched)
                    and 'image_url' not in protected and sources.get('image_url') in ('igdb',None)
                    and entity.image_url!=url):
                if not write:
                    return 'would_update',set(),set()
                catalogue.merge_fields(entity,{'image_url':url},'igdb')
                prev_cov['cover_stamp']=cstamp
                changed=True
                affected.add(entity.id)
        else:
            d=info['data']
            clocks=info['clocks']
            blocked=info['blocked']
            reasons=set(info['reasons'])
            blocking=set(info['blocking'])
            game_cls=igdb_game_class(d)
            attrs_check={'game_class':game_cls,'platforms':[{'id':i} for i in d.get('platforms') or []],
                         'themes':d.get('themes') or []}
            is_excluded=bool(info['scope']=='excluded' or erotic_game(d) or (d.get('platforms') and mobile_only(attrs_check)))
            nonplayable_child=bool(game_cls in CHILD_CLASSES and not playable_child(attrs_check,d.get('name','')))

            active_rels=list(await db.scalars(select(R).where(
                R.source_id==entity.id,R.provider=='igdb',R.relation.in_(CHILD_CLASSES)).with_for_update()))

            # Explicit deletion or confirmed exclusion / nonplayable child -> immediate delivery enforcement.
            if blocked or is_excluded or nonplayable_child:
                for rel in active_rels:
                    if (rel.attributes or {}).get('source_active') is not False:
                        if not write:
                            return 'would_remove_child',set(),set()
                        rel.attributes={**(rel.attributes or {}),'source_active':False}
                        changed=True
                        affected.add(rel.target_id)
                        affected.add(entity.id)
                if erotic_game(d) and not blocked and 'attributes.themes' not in protected and sources.get('attributes.themes') in ('igdb',None):
                    t_stamp=clocks.get('themes',info['stamp'])
                    if t_stamp>max(prev_clocks.get('themes',0),live_fetched):
                        if not write:
                            return 'would_exclude',set(),set()
                        catalogue.merge_fields(entity,{'attributes':{'themes':d.get('themes') or [],'is_erotic':True}},'igdb')
                        prev_clocks['themes']=t_stamp
                        changed=True
                        affected.add(entity.id)
                        purge_public.add(entity.id)
                if blocked:
                    purge_public.add(entity.id)
            elif not blocking:
                values={'attributes':{}}
                # 1. Scalar fields (name, summary, slug, rating_count, hypes, total_rating)
                for key,dest in SCALARS.items():
                    if key not in d:
                        continue
                    stamp=min(int(clocks.get(key,0)),now_ts)
                    if stamp<=max(prev_clocks.get(key,0),live_fetched):
                        continue
                    if dest in protected or sources.get(dest) not in ('igdb',None):
                        continue
                    val=d[key]
                    if key in ('name','summary','slug') and (not isinstance(val,str) or not val.strip()):
                        continue
                    attr=dest.startswith('attributes.')
                    col=dest.split('.')[-1]
                    prev_val=(entity.attributes or {}).get(col) if attr else getattr(entity,col)
                    if prev_val!=val:
                        if key=='name' and isinstance(prev_val,str) and prev_val.strip():
                            existing_former=list((entity.attributes or {}).get('former_names') or [])
                            merged_former=list(dict.fromkeys([*existing_former,prev_val.strip(),*info['former']]))
                            merged_former=[n for n in merged_former if n.casefold()!=val.strip().casefold()][:20]
                            values['attributes']['former_names']=merged_former
                        if attr:
                            values['attributes'][col]=val
                        else:
                            values[col]=val
                    prev_clocks[key]=stamp
                if info['former'] and 'former_names' not in values['attributes']:
                    curr_title=(values.get('name') or entity.name or '').strip().casefold()
                    existing_former=list((entity.attributes or {}).get('former_names') or [])
                    merged_former=list(dict.fromkeys([*existing_former,*info['former']]))
                    merged_former=[n for n in merged_former if n.casefold()!=curr_title][:20]
                    if merged_former!=existing_former:
                        values['attributes']['former_names']=merged_former

                # 2. Release date from first_release_date
                if 'first_release_date' in d:
                    rd_stamp=min(int(clocks.get('first_release_date',0)),now_ts)
                    if rd_stamp>max(prev_clocks.get('first_release_date',0),live_fetched):
                        values['attributes'].update(release_patch(entity.attributes or {},sources,protected,d['first_release_date']))
                        prev_clocks['first_release_date']=rd_stamp

                # 3. Verified cover URL
                if info['cover_url']:
                    cstamp=min(int(info['cover_stamp']),now_ts)
                    if (cstamp>max(prev_cov.get('cover_stamp',0),live_fetched)
                            and 'image_url' not in protected and sources.get('image_url') in ('igdb',None)):
                        if entity.image_url!=info['cover_url']:
                            values['image_url']=info['cover_url']
                        prev_cov['cover_stamp']=cstamp

                # 4. game_class update
                if game_cls!='unknown' and 'game_type' in d:
                    gt_stamp=min(int(clocks.get('game_type',0)),now_ts)
                    if (gt_stamp>max(prev_clocks.get('game_type',0),live_fetched)
                            and 'attributes.game_class' not in protected
                            and sources.get('attributes.game_class') in ('igdb',None)):
                        if (entity.attributes or {}).get('game_class')!=game_cls:
                            values['attributes']['game_class']=game_cls
                        prev_clocks['game_type']=gt_stamp

                if values['attributes'] or len(values)>1:
                    if not write:
                        return 'would_update',set(),set()
                    if not values['attributes']:
                        values.pop('attributes')
                    catalogue.merge_fields(entity,values,'igdb')
                    changed=True
                    affected.add(entity.id)
                    for rel in active_rels:
                        if (rel.attributes or {}).get('source_active') is not False:
                            affected.add(rel.target_id)

                # 5. Child parent move / relationship sync
                effective_cls=(entity.attributes or {}).get('game_class') or game_cls
                if effective_cls in CHILD_CLASSES and d.get('parent_game'):
                    parent_gid=d['parent_game']
                    p_stamp=min(int(clocks.get('parent_game',info['stamp'])),now_ts)
                    if p_stamp>max(prev_clocks.get('parent_game',0),live_fetched):
                        pi=await catalogue.resolve_identity(db,'igdb.game',str(parent_gid))
                        new_parent=await db.get(E,pi.entity_id) if pi else None
                        existing = same_parent(new_parent, parent_gid, entity, effective_cls, active_rels)
                        if not existing and (not new_parent or new_parent.kind!='game' or new_parent.id==entity.id
                                or str(new_parent.attributes.get('igdb_id') or parent_gid)!=str(parent_gid)
                                or new_parent.attributes.get('game_class')!='game'
                                or new_parent.attributes.get('igdb_deleted') or new_parent.attributes.get('is_erotic')
                                or new_parent.attributes.get('source_active') is False
                                or erotic_game(new_parent.attributes) or mobile_only(new_parent.attributes)
                                or {'relationships', 'relationships.' + effective_cls} & protected):
                            # Scalar patches made before discovering the disputed
                            # parent must not commit on the review return path.
                            await db.rollback()
                            return 'parent_review',set(),set()
                        matched_rel=None
                        for rel in active_rels:
                            if rel.target_id==new_parent.id and rel.relation==effective_cls:
                                matched_rel=rel
                            elif (rel.attributes or {}).get('source_active') is not False:
                                if not write:
                                    return 'would_move_child',set(),set()
                                rel.attributes={**(rel.attributes or {}),'source_active':False}
                                changed=True
                                affected.add(rel.target_id)
                        if matched_rel is None:
                            if not write:
                                return 'would_move_child',set(),set()
                            db.add(R(source_id=entity.id,target_id=new_parent.id,provider='igdb',
                                     relation=effective_cls,attributes={'source_active':True}))
                            changed=True
                            affected.add(new_parent.id)
                            affected.add(entity.id)
                        elif (matched_rel.attributes or {}).get('source_active') is False:
                            if not write:
                                return 'would_move_child',set(),set()
                            matched_rel.attributes={**(matched_rel.attributes or {}),'source_active':True}
                            changed=True
                            affected.add(new_parent.id)
                            affected.add(entity.id)
                        prev_clocks['parent_game']=p_stamp
                        prev_cov['parent']=parent_gid
                elif effective_cls not in CHILD_CLASSES and active_rels:
                    for rel in active_rels:
                        if (rel.attributes or {}).get('source_active') is not False:
                            if not write:
                                return 'would_remove_child',set(),set()
                            rel.attributes={**(rel.attributes or {}),'source_active':False}
                            changed=True
                            affected.add(rel.target_id)
                            affected.add(entity.id)

                # 6. 3.2.6 Recommendation reconciliation (withdraw ONLY on complete authoritative 10-item ranked list!)
                if isinstance(d.get('similar_games'),list):
                    sim_ids=[x for x in d['similar_games'] if isinstance(x,int) and x>0 and x!=gid]
                    sim_stamp=min(int(clocks.get('similar_games',0)),now_ts)
                    if sim_stamp>max(prev_clocks.get('similar_games',0),live_fetched):
                        complete_ranked=ranked(d['similar_games'],gid) and 'verify_membership' not in reasons
                        resolved_targets=dict((await db.execute(
                            select(I.external_id,I.entity_id).where(
                                I.namespace=='igdb.game',I.external_id.in_([str(x) for x in sim_ids]))
                        )).all()) if sim_ids else {}
                        desired_ids={resolved_targets[str(x)] for x in sim_ids if str(x) in resolved_targets and resolved_targets[str(x)]!=entity.id}
                        existing_recs=list(await db.scalars(select(R).where(
                            R.source_id==entity.id,R.provider=='igdb',R.relation=='recommendation').with_for_update()))
                        by_target={r.target_id:r for r in existing_recs}
                        rec_changed=False
                        for tid in desired_ids:
                            rel=by_target.get(tid)
                            if rel is None:
                                if not write:return 'would_update_rec',set(),set()
                                db.add(R(source_id=entity.id,target_id=tid,provider='igdb',
                                         relation='recommendation',attributes={'source_active':True}))
                                rec_changed=True
                            elif (rel.attributes or {}).get('source_active') is False:
                                if not write:return 'would_update_rec',set(),set()
                                rel.attributes={**(rel.attributes or {}),'source_active':True}
                                rec_changed=True
                        if complete_ranked:
                            for tid,rel in by_target.items():
                                if tid not in desired_ids and (rel.attributes or {}).get('source_active') is not False:
                                    if not write:return 'would_update_rec',set(),set()
                                    rel.attributes={**(rel.attributes or {}),'source_active':False}
                                    rec_changed=True
                        if rec_changed:
                            changed=True
                            affected.add(entity.id)
                        prev_clocks['similar_games']=sim_stamp

                # 7. 3.2.6 Collection membership reconciliation (withdraw ONLY when observation is complete, not verify_membership)
                if isinstance(d.get('collections'),list):
                    col_ids=[x for x in d['collections'] if isinstance(x,int) and x>0]
                    col_stamp=min(int(clocks.get('collections',0)),now_ts)
                    if col_stamp>max(prev_clocks.get('collections',0),live_fetched):
                        complete_cols='verify_membership' not in reasons
                        resolved_cols=dict((await db.execute(
                            select(I.external_id,I.entity_id).where(
                                I.namespace=='igdb.collection',I.external_id.in_([str(x) for x in col_ids]))
                        )).all()) if col_ids else {}
                        desired_cols={resolved_cols[str(x)] for x in col_ids if str(x) in resolved_cols}
                        existing_cols=list(await db.scalars(select(R).where(
                            R.source_id==entity.id,R.provider=='igdb',R.relation=='series_member').with_for_update()))
                        by_col={r.target_id:r for r in existing_cols}
                        col_changed=False
                        touched_groups=set()
                        for cid in desired_cols:
                            rel=by_col.get(cid)
                            if rel is None:
                                if not write:return 'would_update_col',set(),set()
                                db.add(R(source_id=entity.id,target_id=cid,provider='igdb',
                                         relation='series_member',attributes={'source_active':True}))
                                col_changed=True
                                touched_groups.add(cid)
                            elif (rel.attributes or {}).get('source_active') is False:
                                if not write:return 'would_update_col',set(),set()
                                rel.attributes={**(rel.attributes or {}),'source_active':True}
                                col_changed=True
                                touched_groups.add(cid)
                        if complete_cols:
                            for cid,rel in by_col.items():
                                if cid not in desired_cols and (rel.attributes or {}).get('source_active') is not False:
                                    if not write:return 'would_update_col',set(),set()
                                    rel.attributes={**(rel.attributes or {}),'source_active':False}
                                    col_changed=True
                                    touched_groups.add(cid)
                        if col_changed:
                            changed=True
                            affected.add(entity.id)
                            # Include sibling members of touched collections when headroom is HIGH;
                            # under load, siblings refresh cleanly via SWR / off-peak passes.
                            if touched_groups and allow_relation_fanout:
                                siblings=await db.scalars(select(R.source_id).where(
                                    R.target_id.in_(touched_groups),R.relation=='series_member',
                                    R.attributes['source_active'].astext.is_distinct_from('false')))
                                affected.update(siblings)
                            elif touched_groups:
                                headroom_gate.note_deferred('relations')
                        prev_clocks['collections']=col_stamp

        if not write:
            return ('unchanged',set(),set())
        prev_cov['webhook_fields']=prev_clocks
        if receipt is None:
            receipt=S(provider='igdb',kind=IMPACT_KIND,external_id=native,entity_id=entity.id,
                      payload={'epoch':epoch,'revision':rev},coverage=prev_cov)
            db.add(receipt)
        else:
            receipt.payload={'epoch':epoch,'revision':rev}
            receipt.coverage=prev_cov
        if purge_public:
            await db.execute(_DELETE_PUBLIC,{'ids':[str(w) for w in sorted(purge_public)]})
        await db.flush()
        if snapshot_local(c,gid)!=snap:
            raise Superseded('receipt arrived in flight')
        return ('updated' if changed else 'unchanged'),affected,purge_public


async def rebuild_materialized(factory,eng,work_ids,*,doc_budget=16,cpu_budget_s=1.0,wall_budget_s=2.5):
    """Proactively rebuild stale materialized documents within headroom-aware count, CPU, and wall budgets."""
    rebuilt=Counter()
    if not work_ids:
        return rebuilt
    eff_docs, eff_cpu, eff_wall, hot_only = headroom_gate.proactive_budget(
        doc_budget=doc_budget, cpu_budget_s=cpu_budget_s, wall_budget_s=wall_budget_s,
    )
    if eff_docs <= 0:
        rebuilt['headroom_deferred'] = len(work_ids)
        return rebuilt
    cpu0=time.process_time()
    wall0=time.monotonic()
    async with factory() as db:
        rows=(await db.execute(_MAT_CHECK,{'ids':[str(w) for w in sorted(work_ids)]})).all()
    # Prioritize hot recently-touched documents and primary game_detail ahead of cold game_related.
    def _priority(row):
        ns, ident, variant, version = row
        hot = ram_warmer.is_hot_read_model(ns, ident, variant, version)
        return (0 if hot else 1, 0 if ns == 'game_detail' else 1, int(ident))
    rows = sorted(rows, key=_priority)
    done_count=0
    for ns,ident,variant,version in rows:
        wid=int(ident)
        if hot_only and not ram_warmer.is_hot_read_model(ns, ident, variant, version):
            rebuilt['headroom_deferred']+=1
            continue
        if done_count>=eff_docs or (time.process_time()-cpu0)>=eff_cpu or (time.monotonic()-wall0)>=eff_wall:
            rebuilt['budget_deferred']+=1
            continue
        if ns=='game_detail' and variant=='original' and version==2:
            if await game_read_model.build(eng,wid):
                rebuilt['rebuilt_original']+=1
                done_count+=1
        elif ns=='game_detail' and variant=='public' and version==4:
            async with factory() as db,db.begin():
                await db.connection(execution_options={'isolation_level':'REPEATABLE READ'})
                work=await db.get(E,wid)
                if work and capabilities(work.attributes).searchable and not erotic_game(work.attributes or {}):
                    await game_public_detail._facts(db,work,prepare=True)
                    rebuilt['rebuilt_public']+=1
                    done_count+=1
        elif ns=='game_related' and variant=='detail' and version==2:
            if await related_read_model.build(eng,wid,game=True):
                rebuilt['rebuilt_related']+=1
                done_count+=1
    rebuilt['rebuild_cpu_ms']=int(round((time.process_time()-cpu0)*1000))
    return rebuilt


async def process_batch(factory,eng,c,limit=512,pg_limit=64,write=True,doc_budget=16,cpu_budget_s=1.0,review=False):
    stats=Counter()
    rows=c.execute("""select i.game,i.epoch from impact i
        left join impact_receipt r on r.game=i.game
        where r.epoch is null or r.epoch<i.epoch
        order by i.first_at,i.game limit ?""",(limit,)).fetchall()
    # Reserve part of each batch for fresh direct changes even during a large fan-out.
    # The rest still drains oldest-first. Receipts are checked again at publication.
    fresh=c.execute("""select i.game,i.epoch from impact i
        join observation o on o.endpoint='games' and o.native=i.game
        left join impact_receipt r on r.game=i.game
        where (r.epoch is null or r.epoch<i.epoch) and o.revision>coalesce(r.obs_rev,0)
        order by o.revision desc limit ?""",(min(limit,pg_limit//4),)).fetchall()
    rows=list(dict.fromkeys(fresh+rows))[:limit]
    c.execute('CREATE TABLE IF NOT EXISTS impact_hold(game INTEGER PRIMARY KEY,epoch INTEGER,reason TEXT,checked INTEGER)')
    if review:
        # Only retry a hold for the same observation and impact epoch. Later
        # input stays on the ordinary path. Preserve the adjudication history.
        rows = c.execute("""SELECT h.game,h.epoch FROM impact_hold h
            JOIN impact i USING(game,epoch) JOIN impact_receipt r USING(game,epoch)
            JOIN observation o ON o.endpoint='games' AND o.native=h.game AND o.revision=r.obs_rev
            WHERE h.reason IN ('identity_review','parent_review')
            ORDER BY h.checked,h.game LIMIT ?""",(min(pg_limit,256),)).fetchall()
    settled=[]
    held=[]
    cleared_holds=[]
    affected_all=set()
    pg_checked=0
    timed_out=[]
    deadline=time.monotonic()+105

    # Phase 1: Collect SQLite snapshots and resolve local waiting/noop rows immediately.
    candidates=[]
    for index,(gid,epoch) in enumerate(rows):
        if len(candidates)>=pg_limit:
            stats['deferred']+=len(rows)-index
            break
        snap=snapshot_local(c,gid)
        if snap is None:
            continue
        kind,obs_epoch,rev,_=snap
        if review and (kind!='ready' or info_pending(snap[3]) or obs_epoch!=epoch):
            stats['unverified']+=1
            continue
        if kind=='waiting':
            stats['waiting']+=1
            continue
        if kind=='noop':
            stats['noop']+=1
            settled.append((gid,obs_epoch,0))
            continue
        candidates.append((gid,epoch,snap))

    # Phase 2: One read-only Postgres pre-filter for all candidates (skips write_lock &
    # per-row transactions for not_in_catalogue, active_foreground, and provably unchanged rows).
    ident_map, live_map, receipt_map = ({}, {}, {})
    if candidates and not review:
        ident_map, live_map, receipt_map = await prefilter_batch(factory, [str(g) for g, _, _ in candidates])
    allow_relation_fanout = headroom_gate.allows('relation_fanout')
    now_ts = int(time.time())

    to_apply = []
    for index,(gid,epoch,snap) in enumerate(candidates):
        if time.monotonic() >= deadline:
            stats['budget_exhausted']+=1
            stats['deferred']+=len(candidates)-index
            break
        kind,obs_epoch,rev,_=snap
        native = str(gid)

        if not review:
            ent_info = ident_map.get(native, False)
            if ent_info is False:
                stats['not_in_catalogue']+=1
                settled.append((gid,obs_epoch,rev))
                cleared_holds.append((gid,obs_epoch))
                continue
            if ent_info is not None:
                eid, ekind, ent_attrs, ent_img, ent_sources, ent_protected = ent_info
                if ekind != 'game':
                    stats['not_in_catalogue']+=1
                    settled.append((gid,obs_epoch,rev))
                    cleared_holds.append((gid,obs_epoch))
                    continue
                if str(ent_attrs.get('igdb_id') or native) == native:
                    live_info = live_map.get(native)
                    if live_info is not None:
                        live_eid, live_lease, live_fetched_dt = live_info
                        if live_lease or (live_eid and live_eid != eid):
                            stats['active_foreground']+=1
                            continue
                        live_fetched = live_fetched_dt.replace(tzinfo=timezone.utc).timestamp() if live_fetched_dt else 0
                    else:
                        live_fetched = 0
                    rec_info = receipt_map.get(native)
                    if rec_info is not None and rec_info[0] == eid:
                        if is_definitely_unchanged(gid, snap, ent_attrs, ent_img, ent_sources, ent_protected, live_fetched, rec_info[1], now_ts):
                            stats['unchanged']+=1
                            settled.append((gid,obs_epoch,rev))
                            cleared_holds.append((gid,obs_epoch))
                            continue
        to_apply.append((gid, epoch, snap))

    # Phase 3: Group-commit micro-batches (32 games/tx) for fast write path, with
    # isolated single-game fallback for complex/conflicting rows.
    single_items = []
    if write and not review and to_apply:
        chunk_size = 32
        for pos in range(0, len(to_apply), chunk_size):
            if time.monotonic() >= deadline:
                stats['budget_exhausted']+=1
                stats['deferred']+=len(to_apply)-pos
                break
            chunk = to_apply[pos:pos + chunk_size]
            chunk_outcomes, chunk_affected, chunk_fallback = await apply_chunk(
                factory, c, chunk, allow_relation_fanout=allow_relation_fanout
            )
            affected_all.update(chunk_affected)
            for gid, obs_epoch, rev, outcome in chunk_outcomes:
                stats[outcome]+=1
                if outcome in ('updated','unchanged','not_in_catalogue','version_alias'):
                    settled.append((gid,obs_epoch,rev))
                    cleared_holds.append((gid,obs_epoch))
                elif outcome in ('identity_review','parent_review'):
                    settled.append((gid,obs_epoch,rev))
                    held.append((gid,obs_epoch,outcome))
            single_items.extend(chunk_fallback)
            mode = headroom_gate.snapshot().mode
            if mode.value == 'constrained':
                await asyncio.sleep(.05)
            elif mode.value == 'moderate':
                await asyncio.sleep(.01)
    else:
        single_items = to_apply

    for index,(gid,epoch,snap) in enumerate(single_items):
        if time.monotonic() >= deadline:
            stats['budget_exhausted']+=1
            stats['deferred']+=len(single_items)-index
            break
        kind,obs_epoch,rev,_=snap
        pg_checked+=1
        try:
            outcome,affected,_=await apply_one(factory,c,gid,snap,write,allow_relation_fanout=allow_relation_fanout)
        except Superseded:
            outcome,affected='superseded',set()
        except catalogue.IdentityConflict:
            outcome,affected='identity_review',set()
        except DBAPIError as ex:
            code=getattr(ex.orig,'sqlstate',None)
            if code=='57014' and 'statement timeout' in str(ex.orig):
                # apply_one has left its transaction. Do not acknowledge this
                # epoch. A different game can still make forward progress.
                timed_out.append((gid,obs_epoch))
                outcome,affected='statement_timeout',set()
            elif code in ('55P03','40P01','40001'):
                outcome,affected='busy',set()
            else:
                raise RuntimeError(f'Impact transaction failed ({code or "unknown"})') from None
        stats[outcome]+=1
        affected_all.update(affected)
        if review and outcome == 'not_in_catalogue':
            continue
        if outcome in ('updated','unchanged','not_in_catalogue','version_alias'):
            settled.append((gid,obs_epoch,rev))
            cleared_holds.append((gid,obs_epoch))
        elif outcome in ('identity_review','parent_review'):
            settled.append((gid,obs_epoch,rev))
            held.append((gid,obs_epoch,outcome))
        mode = headroom_gate.snapshot().mode
        if mode.value == 'constrained':
            await asyncio.sleep(.02)
        elif mode.value == 'moderate':
            await asyncio.sleep(.002)
    if write and (settled or held or cleared_holds or timed_out):
        now_ts=int(time.time())
        with c:
            c.execute('BEGIN IMMEDIATE')
            c.execute("""CREATE TABLE IF NOT EXISTS impact_timeout(
                game INTEGER PRIMARY KEY,epoch INTEGER,attempts INTEGER,checked INTEGER)""")
            c.executemany("""INSERT INTO impact_timeout VALUES(?,?,1,?)
                ON CONFLICT(game) DO UPDATE SET epoch=excluded.epoch,checked=excluded.checked,
                attempts=CASE WHEN impact_timeout.epoch=excluded.epoch THEN impact_timeout.attempts+1 ELSE 1 END""",
                [(g,ep,now_ts) for g,ep in timed_out])
            c.executemany('DELETE FROM impact_timeout WHERE game=? AND epoch<=?',
                          [(g,ep) for g,ep,_ in settled])
            if review and cleared_holds:
                c.execute("""CREATE TABLE IF NOT EXISTS impact_review_history(
                    game INTEGER,epoch INTEGER,reason TEXT,checked INTEGER,resolved INTEGER,
                    PRIMARY KEY(game,epoch))""")
                c.executemany("""INSERT OR IGNORE INTO impact_review_history
                    SELECT h.game,h.epoch,h.reason,h.checked,? FROM impact_hold h
                    JOIN impact i USING(game,epoch) WHERE h.game=? AND h.epoch=?""",
                    [(now_ts,g,ep) for g,ep in cleared_holds])
                cleared_holds = [(g,ep) for g,ep in cleared_holds if c.execute(
                    "SELECT 1 FROM impact_review_history WHERE game=? AND epoch=?",(g,ep)).fetchone()]
            if settled:
                c.executemany("""INSERT OR REPLACE INTO impact_receipt(game,epoch,obs_rev,checked)
                    SELECT game,epoch,?,? FROM impact WHERE game=? AND epoch=?""",
                    [(rev,now_ts,gid,ep) for gid,ep,rev in settled])
            if held:
                c.executemany("""INSERT OR REPLACE INTO impact_hold(game,epoch,reason,checked)
                    SELECT game,epoch,?,? FROM impact WHERE game=? AND epoch=?""",
                    [(reason,now_ts,gid,ep) for gid,ep,reason in held])
            if cleared_holds:
                c.executemany('DELETE FROM impact_hold WHERE game=? AND epoch<=?', cleared_holds)
    if write and affected_all:
        rebuilt=await rebuild_materialized(factory,eng,affected_all,doc_budget=doc_budget,cpu_budget_s=cpu_budget_s)
        stats.update(rebuilt)
    return stats


def info_pending(info):
    return not info or info.get("blocking") or info.get("blocked") or info.get("scope") == "excluded"


async def run(write,limit=2048,pg_limit=64,doc_budget=16,cpu_budget_s=1.0,review=False):
    t=time.monotonic()
    async with engine.connect() as conn:
        if await conn.scalar(text('select current_database()'))!='anylist_preview_beta':
            raise ValueError('wrong database')
    with (HOME/'impact.lock').open('a') as lock,closing(sqlite3.connect((HOME/'receipts.db').as_uri()+'?mode=rw',uri=True,timeout=5)) as c:
        fcntl.flock(lock,fcntl.LOCK_EX|fcntl.LOCK_NB)
        setup_local(c,MIRROR,INDEX)
        stats=await process_batch(AsyncSessionLocal,engine,c,limit=limit,pg_limit=pg_limit,
                                  write=write,doc_budget=doc_budget,cpu_budget_s=cpu_budget_s,review=review)
        remaining=c.execute("""select count(*) from impact i
            left join impact_receipt r on r.game=i.game
            where r.epoch is null or r.epoch<i.epoch""").fetchone()[0]
        print(dump(dict(stats=dict(stats),remaining=remaining,seconds=round(time.monotonic()-t,3))))
    await engine.dispose()


if __name__=='__main__':
    write='--apply' in sys.argv
    limit=int(sys.argv[sys.argv.index('--limit')+1]) if '--limit' in sys.argv else 2048
    pg_limit=int(sys.argv[sys.argv.index('--pg-limit')+1]) if '--pg-limit' in sys.argv else 64
    asyncio.run(run(write,limit=limit,pg_limit=pg_limit,review='--review' in sys.argv))
