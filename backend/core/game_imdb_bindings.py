"""Verified or reviewed IMDb bindings on existing IGDB catalogue games."""
import hashlib
import json
import os
import uuid
from datetime import datetime, timedelta, timezone

from sqlalchemy import and_, func, or_, select, update
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.orm import aliased

from core import catalogue
from core.catalogue_providers import ProviderError, ProviderHTTP
from core.game_browse_sources import GameBrowseSources
from core.game_credit_sources import GameCreditSources
from core.game_imdb_mapping import game_mapping
from core.game_imdb_source import IMDbGameSource, identifier, game_header
from core.game_imdb_snapshot import DATASET, title_header, title_reference, title_with_fallback
from core.game_types import capabilities
from models.catalogue import CatalogueEntity, CatalogueIdentity, CatalogueCredit, CatalogueRelationship, MetadataSnapshot

BINDING_REVISION='game_binding_revision'
DISPLAY_BINDING_FIELDS = ('igdb_id', 'mapping_state', 'evidence_revision', 'title_type', 'matcher_version')


class GameNotEligible(catalogue.IdentityConflict):
    pass


def verified_bindings(title_ids=None):
    """Explicit bindings whose current IGDB root still agrees with their evidence."""
    igdb=aliased(CatalogueIdentity)
    from core.game_title_match import SUPPORTED_VERSIONS
    query=select(CatalogueIdentity.external_id.label('imdb_id'),CatalogueIdentity.entity_id.label('work_id'),
        CatalogueEntity.name.label('game_title'),CatalogueIdentity.evidence['igdb_id'].astext.label('igdb_id')).join(
        CatalogueEntity,CatalogueEntity.id==CatalogueIdentity.entity_id).where(CatalogueEntity.kind=='game',
        CatalogueIdentity.namespace=='imdb.title',CatalogueIdentity.source.in_(('reviewed','wikidata','matched')),
        func.coalesce(CatalogueIdentity.evidence['mapping_state'].astext,'active')=='active',
        or_(CatalogueIdentity.source!='matched',CatalogueIdentity.evidence['matcher_version'].as_integer().in_(SUPPORTED_VERSIONS)),
        CatalogueIdentity.evidence['title_type'].astext=='videoGame',
        or_(CatalogueEntity.attributes['igdb_id'].astext.is_(None),
            CatalogueEntity.attributes['igdb_id'].astext==CatalogueIdentity.evidence['igdb_id'].astext),
        select(igdb.id).where(igdb.entity_id==CatalogueEntity.id,igdb.namespace=='igdb.game',
            igdb.external_id==CatalogueIdentity.evidence['igdb_id'].astext).exists())
    return query.where(CatalogueIdentity.external_id.in_(title_ids)) if title_ids is not None else query


def shared_editions(work_id=None):
    """Reviewed sibling editions borrow one verified title without merging IGDB works."""
    link = MetadataSnapshot
    root = aliased(CatalogueIdentity)
    sibling = aliased(CatalogueEntity)
    other = aliased(CatalogueIdentity)
    owner = verified_bindings().where(CatalogueIdentity.source == 'reviewed').subquery()
    query = select(link.entity_id.label('work_id'), owner.c.work_id.label('owner_id'),
                   owner.c.imdb_id, root.external_id.label('igdb_id')).select_from(link).join(
        owner, (owner.c.imdb_id == link.payload['title_id'].astext)
        & (owner.c.igdb_id == link.payload['owner_igdb_id'].astext)).join(
        root, (root.entity_id == link.entity_id) & (root.namespace == 'igdb.game')
        & (root.external_id == link.payload['igdb_id'].astext)).join(
        sibling, sibling.id == link.entity_id).where(
        link.provider == 'imdb', link.kind == 'game_credit_shared',
        link.external_id == link.payload['igdb_id'].astext,
        link.coverage['reviewed'].astext == 'true', owner.c.work_id != link.entity_id,
        sibling.kind == 'game',
        or_(sibling.attributes['igdb_id'].astext == root.external_id,
            and_(sibling.attributes['igdb_id'].astext.is_(None),
                ~select(other.id).where(other.entity_id == link.entity_id,
                    other.namespace == 'igdb.game', other.id != root.id).correlate(link, root).exists())),
        ~select(CatalogueIdentity.id).where(CatalogueIdentity.entity_id == link.entity_id,
            CatalogueIdentity.namespace == 'imdb.title').correlate(link).exists())
    return query.where(link.entity_id == work_id) if work_id is not None else query


async def revision(db):
    return await db.scalar(select(MetadataSnapshot.coverage['revision'].astext).where(
        MetadataSnapshot.provider=='imdb',MetadataSnapshot.kind==BINDING_REVISION,MetadataSnapshot.external_id=='current'))


def now():
    return datetime.now(timezone.utc).replace(tzinfo=None)


async def context(db,work_id,*,participation=False):
    work=await db.get(CatalogueEntity,work_id)
    from core.game_types import CREDIT_CHILDREN,INDEPENDENT,mobile_only
    child = bool(work and participation and not mobile_only(work.attributes)
                 and (work.attributes or {}).get('game_class') in CREDIT_CHILDREN)
    if child:
        parent=aliased(CatalogueEntity)
        parents=(await db.execute(select(CatalogueRelationship.target_id,parent.kind,parent.attributes['game_class'].astext).join(parent,parent.id==CatalogueRelationship.target_id).where(
            CatalogueRelationship.source_id==work_id,CatalogueRelationship.relation==(work.attributes or {})['game_class'],
            CatalogueRelationship.attributes['source_active'].astext.is_distinct_from('false')))).all()
        child=len(parents)==1 and parents[0][1]=='game' and parents[0][2] in INDEPENDENT-{'port'}
    if not work or work.kind!='game' or not (capabilities(work.attributes).searchable or child):
        raise GameNotEligible('A searchable IGDB game or expansion is required')
    identities=list(await db.scalars(select(CatalogueIdentity).where(CatalogueIdentity.entity_id==work_id)))
    game_ids=[row for row in identities if row.namespace=='igdb.game']
    native={row.external_id for row in game_ids}
    primary=(work.attributes or {}).get('igdb_id')
    if primary is None:
        roots={(row.evidence or {}).get('cross_reference',{}).get('external_id') for row in game_ids
            if (row.evidence or {}).get('cross_reference',{}).get('namespace')=='igdb.game'}
        primary=next(iter(roots)) if len(roots)==1 else None
    if primary is not None and str(primary) in native:
        native={str(primary)}  # Explicit edition aliases retain their IGDB parent root.
    titles=[row for row in identities if row.namespace=='imdb.title']
    if not native and not titles and any(row.namespace == 'steam.app' for row in identities):
        raise GameNotEligible('Steam-only games need an IGDB root before IMDb mapping')
    if len(native)!=1 or len(titles)>1:
        raise catalogue.IdentityConflict('Conflicting game identities require review')
    return work,next(iter(native)),titles[0] if titles else None,[row.external_id for row in identities if row.namespace=='wikidata.item']


def binding_view(binding):
    return {'id':binding.external_id,'source':binding.source,'reviewed':binding.source=='reviewed',
            'evidence':binding.evidence,'url':f'https://www.imdb.com/title/{binding.external_id}/'}


async def validate_support(db,proof):
    """Reject evidence that changed between provider verification and publication."""
    support=proof.get('support') or {}
    if support.get('check_wikidata_generation'):
        from models.game_mapping import GameMappingGeneration
        current=await db.scalar(select(GameMappingGeneration.id).where(GameMappingGeneration.source=='wikidata',
            GameMappingGeneration.active.is_(True)))
        if current!=support.get('wikidata_generation'):raise ProviderError('stale_mapping')
    from core.game_source_cache import GameSourceCache
    for snapshot in support.get('snapshots',[]):
        row=(await db.execute(GameSourceCache.query(snapshot['provider'],snapshot['kind'],snapshot['key'])
            .with_only_columns(MetadataSnapshot.payload['fingerprint'].astext,MetadataSnapshot.expires_at)
            .with_for_update(read=True))).one_or_none()
        if not row or row[0]!=snapshot['fingerprint'] or not row[1] or row[1]<=now():raise ProviderError('stale_mapping')
    for snapshot in support.get('wiki_snapshots',[]):
        row=(await db.execute(GameSourceCache.query('wikidata',snapshot['kind'],snapshot['key'])
            .with_only_columns(MetadataSnapshot.fetched_at,MetadataSnapshot.expires_at)
            .with_for_update(read=True))).one_or_none()
        if not row or not row[0] or row[0].isoformat()!=snapshot['fetched_at'] or not row[1] or row[1]<=now():
            raise ProviderError('stale_mapping')
    if generation:=support.get('imdb_generation'):
        from models.game_mapping import GameMappingGeneration
        if not await db.scalar(select(GameMappingGeneration.id).where(GameMappingGeneration.id==generation,
            GameMappingGeneration.active.is_(True),GameMappingGeneration.observed_at>=now()-timedelta(days=2))):
            raise ProviderError('stale_mapping')
    if candidate_key:=support.get('candidate_key'):
        from core.game_source_cache import GameSourceCache
        fingerprint=await db.scalar(GameSourceCache.query('igdb','game_title_candidates',candidate_key)
            .with_only_columns(MetadataSnapshot.payload['scope_fingerprint'].astext))
        if fingerprint!=support.get('candidate_fingerprint'):raise ProviderError('stale_mapping')


class GameIMDbBindings:
    def __init__(self,sessions,*,source=None,wiki=None):
        self.sessions=sessions
        self.source=source or IMDbGameSource(ProviderHTTP(session_factory=sessions))
        self.wiki=wiki or GameCreditSources(GameBrowseSources(sessions))
        self.cache=self.wiki.sources.cache

    async def resolve(self,work_id, *, previous_miss=None, imdb_first=False, candidate=None):
        async with self.sessions() as db:
            try:
                work,native,binding,items=await context(db,work_id,participation=True)
            except GameNotEligible:
                work=await db.get(CatalogueEntity,work_id)
                from core.game_types import CREDIT_CHILDREN, mobile_only
                attrs=(work.attributes or {}) if work else {}
                if work and work.kind=='game' and not mobile_only(attrs) and attrs.get('game_class','unknown') in CREDIT_CHILDREN|{'unknown'}:
                    # Primary/type/parent evidence may still be arriving. This
                    # dependency gap is not a verified exclusion.
                    raise ProviderError('retry_pending')
                return {'status':'excluded','imdb_id':None}
            if binding:
                # A reviewed selection is never remapped by background lookup.
                bound_native=(binding.evidence or {}).get('igdb_id')
                if bound_native is not None and str(bound_native)!=native:
                    if binding.source!='reviewed':
                        from core.game_mapping_lifecycle import quarantine
                        await quarantine(db,binding,'changed_igdb_root');await db.commit()
                    return {'status':'conflict','imdb_id':None}
                from core.game_title_match import SUPPORTED_VERSIONS
                from core.game_version_scope import predates_version,VERSION as SCOPE_VERSION
                pending=binding.source!='reviewed' and ((binding.evidence or {}).get('mapping_state','active')!='active'
                    or binding.source=='matched' and (binding.evidence or {}).get('matcher_version') not in SUPPORTED_VERSIONS
                    or binding.source=='wikidata' and (binding.evidence or {}).get('version_scope_policy')!=SCOPE_VERSION
                        and predates_version((binding.evidence or {}).get('imdb_identity') or {},work.attributes or {}))
                if not pending:return {'status':'bound','binding':binding_view(binding)}
                retained={'id':binding.external_id,'source':binding.source,'evidence':dict(binding.evidence or {})}
            else:retained=None
            slug=(work.attributes or {}).get('slug') or (work.attributes or {}).get('igdb_slug')
        if retained:return await self.revalidate(work_id,native,retained)
        if imdb_first:
            # A pre-transition retry may have no IMDb evidence at all.
            if not candidate or candidate.get('igdb_id') != native:
                return {'status':'unmapped','imdb_id':None}
            reference = await title_reference(self.sessions, candidate['id'])
            if not reference or reference['generation'] != candidate['imdb_generation']:
                return {'status':'unresolved','reason':'stale_mapping'}
            from core.game_mapping_index import complete_wikidata_generation
            wiki=await complete_wikidata_generation(self.sessions)
            if not wiki or wiki['id']!=candidate['wiki_generation']:
                return {'status':'unresolved','reason':'stale_mapping'}
            return await self.revalidate(work_id,native,candidate,reference=reference)
        from core.game_mapping_index import complete_wikidata_generation, lookup as index_lookup, wikidata_generation
        complete_wiki = await complete_wikidata_generation(self.sessions)
        if complete_wiki:
            wiki_generation = complete_wiki['id']
            wiki_rows = await index_lookup(self.sessions, 'wikidata', igdb_id=native, igdb_slug=slug, max_age=timedelta(days=7))
            if not wiki_rows:
                mapped = {'status': 'unmapped', 'imdb_id': None}
            else:
                entities = {row['native']: row['value'] for row in wiki_rows}
                mappings = [game_mapping(raw, native, slug) for raw in entities.values()]
                canonical = {raw['id'] for raw in entities.values()}
                titles = {row['imdb_id'] for row in mappings if row['status'] == 'verified'}
                if len(canonical) != 1 or any(row['status'] == 'conflict' for row in mappings) or len(titles) > 1:
                    mapped = {'status': 'conflict', 'imdb_id': None, 'mappings': mappings}
                elif not titles:
                    mapped = {'status': 'unmapped', 'imdb_id': None, 'mappings': mappings}
                elif any(row['status'] != 'verified' for row in mappings):
                    mapped = {'status': 'conflict', 'imdb_id': None, 'mappings': mappings}
                else:
                    mapped = mappings[0]
            cached = {'data': mapped, 'fetched_at': complete_wiki['observed_at'], 'stale': False}
            mapped = {**mapped, '_support': {'check_wikidata_generation': True, 'wikidata_generation': wiki_generation,
                'wiki_snapshots': []}}
        else:
            wiki_generation=await wikidata_generation(self.sessions)
            key=hashlib.sha256(json.dumps([native,slug,sorted(items)]).encode()).hexdigest()
            async def lookup():
                candidates=items
                if not candidates:
                    bridge=await self.wiki.game_item(int(native),slug)
                    candidates=[bridge['data']['item']] if bridge['data']['item'] else []
                if not candidates:return {'status':'unmapped','imdb_id':None}
                fetched=await self.wiki.entities(candidates)
                entities=fetched['data']['entities']
                if set(entities)!=set(candidates):raise ProviderError('bad_response')
                mappings=[game_mapping(raw,native,slug) for raw in entities.values()]
                canonical={raw['id'] for raw in entities.values()}
                titles={row['imdb_id'] for row in mappings if row['status']=='verified'}
                if len(canonical)!=1 or any(row['status']=='conflict' for row in mappings) or len(titles)>1:
                    return {'status':'conflict','imdb_id':None,'mappings':mappings}
                if not titles:return {'status':'unmapped','imdb_id':None,'mappings':mappings}
                if any(row['status']!='verified' for row in mappings):
                    return {'status':'conflict','imdb_id':None,'mappings':mappings}
                return mappings[0]
            cached=await self.cache.get('wikidata','game_imdb_mapping',key,lookup,
                ttl=timedelta(days=7),max_stale=timedelta(days=30))
            mapped=cached['data']
            if cached.get('stale'):return {'status':'unresolved','reason':'mapping_support_stale'}
            mapped={**mapped,'_support':{'check_wikidata_generation':True,'wikidata_generation':wiki_generation,
                'wiki_snapshots':[{'kind':'game_imdb_mapping','key':key,'fetched_at':cached['fetched_at']}] if cached.get('fetched_at') else []}}
        if mapped['status']!='verified':
            return await self.reverse_lookup(work_id,native,mapped,previous_miss=previous_miss,
                local_revision=work.updated_at.isoformat())
        title_id=mapped['imdb_id']
        cached_header = {}

        async def cached_title(native):
            cached_header.update(await self.cache.get('imdb','game_imdb_identity',native,
                lambda:self.source.title(native),ttl=timedelta(days=30),max_stale=timedelta(days=90)))
            return cached_header['data']

        local_ref = await title_reference(self.sessions, title_id) if os.environ.get('GAME_IMDB_LOCAL_INDEX_FIRST') == '1' else None
        if local_ref:
            header = title_header(local_ref['value'])
            cached_header['fetched_at'] = local_ref['observed_at'].isoformat()
        else:
            header = await title_with_fallback(self.sessions, cached_title, title_id)
        game_header(header,title_id)
        from core.game_version_scope import predates_version
        if predates_version(header,work.attributes or {}):
            from core.game_imdb_discovery_source import GameIMDbDiscoverySource
            checked=await GameIMDbDiscoverySource(self.sessions,sources=self.wiki.sources,wiki=self.wiki).page(
                [title_id],titles={title_id:{'id':title_id,'title':header['titleText']['text'],
                    'year':(header.get('releaseYear') or {}).get('year')}})
            outcome=checked['outcomes'][0]
            if checked.get('stale') or outcome['status']!='verified' or str(outcome.get('igdb_id'))!=native:
                return {'status':'unresolved','reason':'version_scope_mismatch'}
        return await self.save(work_id,title_id,'wikidata',{
            'title_type':'videoGame','igdb_id':native,'wikidata':mapped['evidence'],
            'mapping_fetched_at':cached['fetched_at'],'identity_fetched_at':cached_header.get('fetched_at'),
            'imdb_identity':header},expected_igdb=native)

    async def observe_title(self, title_id, reference=None):
        if os.environ.get('GAME_IMDB_LOCAL_INDEX_FIRST') == '1':
            local_ref = reference or await title_reference(self.sessions, title_id)
            if local_ref and local_ref.get('value'):
                obs = local_ref.get('observed_at')
                return title_header(local_ref['value']), obs.isoformat() if hasattr(obs, 'isoformat') else obs
        observed_at = None

        async def live(native):
            nonlocal observed_at
            header = await self.source.title(native)
            observed_at = now().isoformat()
            return header

        header = await title_with_fallback(self.sessions, live, title_id, reference)
        return header, observed_at

    async def reverse_lookup(self,work_id,native,previous,*,previous_miss=None,local_revision=None):
        from core.game_mapping_index import lookup,wikidata_generation
        from core.game_title_candidates import FIELDS,retrieve
        from core.game_title_match import decide
        from models.game_mapping import GameMappingGeneration
        if previous.get('reason')=='explicit_identity_conflict':return previous
        wiki_support=previous.get('_support') or {'check_wikidata_generation':True,
            'wikidata_generation':await wikidata_generation(self.sessions),'wiki_snapshots':[]}
        async with self.sessions() as db:
            generation=await db.scalar(select(GameMappingGeneration.id).where(GameMappingGeneration.source=='imdb',
                GameMappingGeneration.active.is_(True),GameMappingGeneration.observed_at>=now()-timedelta(days=2)))
        if not generation:return previous
        if (previous_miss and previous['status'] == 'unmapped' and
                previous_miss.get('dataset_generation') == generation and
                previous_miss.get('local_revision') == local_revision):
            return {'status': 'unmapped', 'checked_no_connection': True, 'local_miss': previous_miss}
        rows=await self.wiki.sources.igdb('games',f'fields {FIELDS}; where id={int(native)}; limit 1;')
        if len(rows)!=1 or str(rows[0].get('id'))!=native:raise ProviderError('identity_conflict')
        raw=rows[0];names=[raw['name'],*[row['name'] for row in raw.get('alternative_names',[]) if isinstance(row.get('name'),str)]]
        wiki_rows=await lookup(self.sessions,'wikidata',igdb_id=native)
        local_ids=[]
        for row in wiki_rows:
            mapped=game_mapping(row['value'],native,(raw.get('slug') or ''))
            if mapped['status']=='verified' and mapped.get('imdb_id'):
                local_ids.append(mapped['imdb_id'])
        titles=await lookup(self.sessions,'imdb',natives=sorted(set(local_ids))) if local_ids else []
        if not titles:
            titles=await lookup(self.sessions,'imdb',names=names)
        if len(titles)>=101:return {'status':'unresolved','reason':'incomplete_candidates'}
        accepted=[];possible=[]
        uncertain=False
        for title in titles:
            decision=decide(title['value'],[raw],complete=True,branches=[{'kind':'local_imdb_index','generation':generation,'complete':True}])
            if decision['status']=='verified':accepted.append((title,decision))
            elif decision['evidence']['candidates']:
                possible.append((title,decision))
                if title['value'].get('year') is None or not decision['evidence']['candidates'][0]['years']:uncertain=True
        if not accepted and len(possible)==1:accepted=possible;uncertain=False
        if len(accepted)!=1 or uncertain:
            checked_no_connection = previous['status'] == 'unmapped' and not accepted and not possible
            miss = {}
            if checked_no_connection and local_revision is not None:
                from core.game_title_match import spelling
                miss = {'local_miss': {'dataset_generation': generation, 'local_revision': local_revision,
                    'names': sorted({spelling(name) for name in names if spelling(name)})}}
            return {'status': 'unresolved' if accepted or uncertain else 'unmapped', 'reason': 'local_title_candidates',
                'checked_no_connection': checked_no_connection, **miss}
        title,decision=accepted[0];title_id=title['native']
        from core.wikidata_claims import snak_value
        for mapping in previous.get('mappings',[]):
            claims={snak_value(row.get('mainsnak')) for row in mapping.get('evidence',{}).get('P345',[])}-{None}
            if claims and claims!={title_id}:return previous
        current,observed_at=await self.observe_title(title_id,title)
        current_title={**title['value'],'id':title_id,'title':current['titleText']['text'],'year':(current.get('releaseYear') or {}).get('year')}
        candidate=await retrieve(self.wiki.sources,current_title)
        proof=decide(current_title,candidate['data']['rows'],complete=candidate['data']['complete'] and not candidate['stale'],branches=candidate['data']['branches'])
        deeper=[]
        from core.game_mapping_policy import corroboration_useful
        if proof['status']=='unresolved' and candidate['data']['complete'] and not candidate['stale'] and corroboration_useful(proof):
            from core.game_match_support import corroborate
            extra,deeper=await corroborate(self.wiki.sources,current_title,candidate['data']['rows'])
            proof=decide(current_title,candidate['data']['rows'],complete=True,branches=candidate['data']['branches'],corroboration=extra)
        if proof['status']!='verified' or str(proof['igdb_id'])!=native:
            return {'status':'unresolved','reason':'changed_imdb_identity'}
        if previous.get('status')=='conflict':
            from core.wikidata_claims import qualified
            scope={int(native),*[row['id'] for row in proof['evidence'].get('rename_scope',[])]}
            slugs={row.get('slug') for row in candidate['data']['rows'] if row['id'] in scope}-{None}
            mappings=previous.get('mappings',[])
            if not mappings:return previous
            for mapping in mappings:
                evidence=mapping.get('evidence',{})
                ids=[snak_value(row.get('mainsnak')) for row in evidence.get('P9043',[])]
                ids.extend(value for row in evidence.get('P5794',[]) for value in qualified(row,'P9043'))
                names=[snak_value(row.get('mainsnak')) for row in evidence.get('P5794',[])]
                if not ids and not names:return previous
                if any(not isinstance(value,str) or not value.isdigit() or int(value) not in scope for value in ids):return previous
                if not ids and any(value not in slugs for value in names):return previous
        from core.game_imdb_discovery_source import GameIMDbDiscoverySource,project_game
        from core.game_types import igdb_game_class,CREDIT_CHILDREN
        games={row['id']:row for row in candidate['data']['rows']}
        parent=raw.get('parent_game')
        if igdb_game_class(raw) in CREDIT_CHILDREN and isinstance(parent,dict) and parent.get('id') not in games:
            games.update(await GameIMDbDiscoverySource(self.sessions,sources=self.wiki.sources,wiki=self.wiki).games({parent['id']}))
        projected=project_game(title_id,raw,games,proof['evidence'])
        if projected['status']!='verified':return projected
        proof['evidence'].update(direction='igdb_to_imdb',support={**wiki_support,'imdb_generation':generation,
            'candidate_key':candidate['data'].get('scope_key'),'candidate_fingerprint':candidate['data'].get('scope_fingerprint'),
            'candidate_observations':candidate['data'].get('scope_observations',{}),'snapshots':deeper},
            dependencies=[f'wikidata-imdb:{title_id}',
            f'igdb-query:{candidate["data"].get("scope_key","")}',
            *[f'igdb-name:{name}' for name in candidate['data'].get('scope_names',[])],
            *[f'support:{row["provider"]}:{row["kind"]}:{row["key"]}' for row in deeper],
            *[f'wikidata:{mapping["evidence"]["wikidata_id"]}' for mapping in previous.get('mappings',[])
                if mapping.get('evidence',{}).get('wikidata_id')]])
        return await self.save(work_id,title_id,'matched',{'title_type':'videoGame','igdb_id':native,
            'matching':proof['evidence'],'imdb_identity':current,'identity_fetched_at':observed_at},
            expected_igdb=native,participation=True)

    async def revalidate(self,work_id,native,previous,*,reference=None):
        from core.game_imdb_discovery_source import GameIMDbDiscoverySource
        if reference:
            header=title_header(reference['value'])
            observed_at=reference['observed_at'].isoformat()
        else:
            header,observed_at=await self.observe_title(previous['id'])
        title={'id':previous['id'],'title':header['titleText']['text'],'year':(header.get('releaseYear') or {}).get('year')}
        result=await GameIMDbDiscoverySource(self.sessions,sources=self.wiki.sources,wiki=self.wiki).page([previous['id']],titles={previous['id']:title})
        outcome=result['outcomes'][0]
        if (not result.get('stale') and outcome['status']=='verified' and not outcome.get('credit_parent')
                and str(outcome['igdb_id'])==native):
            matched=outcome.get('binding_source')=='matched'
            proof=outcome['evidence']
            if reference:
                proof={**proof,'support':{**proof.get('support',{}),'imdb_generation':reference['generation'],
                    'check_wikidata_generation':True,'wikidata_generation':previous['wiki_generation']}}
            return await self.save(work_id,previous['id'],'matched' if matched else 'wikidata',{
                'title_type':'videoGame','igdb_id':native,'matching' if matched else 'wikidata':proof,
                'imdb_identity':header,'identity_fetched_at':observed_at},expected_igdb=native,participation=True,
                candidate=reference is not None)
        if reference:
            return {'status':'unresolved','reason':'unverified_candidate'}
        if not result.get('stale') and outcome['status'] in ('verified','conflict','excluded'):
            async with self.sessions() as db:
                await catalogue.write_lock(db)
                _,current,binding,_=await context(db,work_id,participation=True)
                if current==native and binding and binding.external_id==previous['id'] and binding.source!='reviewed':
                    from core.game_mapping_lifecycle import quarantine
                    await quarantine(db,binding,'incompatible_current_evidence');await db.commit()
            return {'status':'conflict','imdb_id':None}
        return {'status':'unresolved','reason':'mapping_support_stale'}

    async def review(self,work_id,title_id,reviewer_id,reason):
        identifier(title_id)
        if not isinstance(reason,str) or not 3<=len(reason.strip())<=1000:
            raise ProviderError('invalid_request')
        async with self.sessions() as db:
            _,native,_,_=await context(db,work_id)
        header=await self.source.title(title_id)
        game_header(header,title_id)
        return await self.save(work_id,title_id,'reviewed',{
            'title_type':'videoGame','igdb_id':native,'reviewer_id':reviewer_id,'reason':reason.strip(),
            'validated_at':now().isoformat(),'imdb_identity':header},expected_igdb=native)

    async def save(self,work_id,title_id,source,evidence,*,expected_igdb,participation=False,candidate=False):
        identifier(title_id)
        from core.game_title_match import VERSION
        dependencies=[f'imdb:{title_id}',f'igdb:{expected_igdb}']
        if item:=(evidence.get('wikidata') or {}).get('wikidata_id'):dependencies.append(f'wikidata:{item}')
        proof=evidence.get('matching') or {}
        from core.game_title_match import spelling
        for name in [(proof.get('imdb') or {}).get('title'),*(proof.get('imdb') or {}).get('aliases',[])]:
            if spelling(name):dependencies.extend([f'imdb-name:{spelling(name)}',f'igdb-name:{spelling(name)}'])
        dependencies.extend(proof.get('dependencies',[]))
        from core.game_version_scope import VERSION as SCOPE_VERSION
        evidence={**evidence,'mapping_state':'active','matcher_version':VERSION,'version_scope_policy':SCOPE_VERSION,'evidence_revision':uuid.uuid4().hex,
            'dependencies':sorted(set([*dependencies,*evidence.get('dependencies',[])]))}
        async with self.sessions() as db:
            await catalogue.write_lock(db)
            if source=='matched':
                await validate_support(db,proof)
            elif source=='wikidata':
                await validate_support(db,evidence.get('wikidata') or {})
            _,native,old,_=await context(db,work_id,participation=participation)
            if candidate:
                from core.game_credit_parents import KIND as PARENT_KIND
                job=await db.scalar(select(MetadataSnapshot).where(MetadataSnapshot.provider=='imdb',
                    MetadataSnapshot.kind=='game_credit_job',MetadataSnapshot.external_id==str(work_id)).with_for_update())
                if (not job or (job.payload.get('imdb_candidate') or {}).get('id')!=title_id
                        or job.coverage.get('reviewed') or title_id in (job.coverage.get('reviewed_candidates') or [])
                        or old or await db.scalar(shared_editions(work_id)) or await db.scalar(
                        select(MetadataSnapshot.id).where(MetadataSnapshot.provider=='imdb',
                            MetadataSnapshot.kind.in_((PARENT_KIND,'game_credit_alias')),MetadataSnapshot.external_id==title_id))
                        or await db.scalar(select(CatalogueIdentity.id).where(CatalogueIdentity.namespace=='imdb.title',
                            CatalogueIdentity.external_id==title_id))):
                    raise catalogue.IdentityConflict('IMDb candidate is already claimed')
            if native!=expected_igdb:
                raise catalogue.IdentityConflict('Game identity changed during verification')
            if old and old.external_id!=title_id and source!='reviewed':
                raise catalogue.IdentityConflict('IMDb mapping conflict requires review')
            if old and old.source=='reviewed' and source!='reviewed':
                return {'status':'bound','binding':binding_view(old)}
            if not old and source=='matched' and proof.get('version_reference'):
                previous=await db.scalar(select(CatalogueIdentity).where(CatalogueIdentity.namespace=='imdb.title',
                    CatalogueIdentity.external_id==title_id))
                if previous and previous.entity_id!=work_id:
                    from core.game_version_scope import correction_reference
                    valid_root=await db.scalar(select(CatalogueIdentity.id).where(CatalogueIdentity.entity_id==previous.entity_id,
                        CatalogueIdentity.namespace=='igdb.game',CatalogueIdentity.external_id==(previous.evidence or {}).get('igdb_id')))
                    if previous.source!='wikidata' or not valid_root or not correction_reference(proof,previous.evidence or {},native):
                        raise catalogue.IdentityConflict('Version identity correction requires matching automatic source evidence')
                    db.add(MetadataSnapshot(provider='imdb',kind='game_binding_correction',external_id=uuid.uuid4().hex,
                        entity_id=work_id,payload={'previous_work_id':previous.entity_id,'previous':binding_view(previous),
                            'matching':proof},fetched_at=now()))
                    from core.game_mapping_lifecycle import quarantine
                    await quarantine(db,previous,'verified_original_version')
                    previous.entity_id=work_id
                    old=previous
            changed=source=='reviewed' and (not old or old.external_id!=title_id)
            mapping_changed=not old or old.external_id!=title_id or (old.evidence or {}).get('igdb_id')!=evidence.get('igdb_id') or (old.evidence or {}).get('mapping_state','active')!='active'
            if source=='reviewed':
                db.add(MetadataSnapshot(provider='imdb',kind='game_binding_review',external_id=uuid.uuid4().hex,
                    entity_id=work_id,payload={'previous':binding_view(old) if old else None,
                        'selection':title_id,'review':evidence},fetched_at=now()))
            if old and old.external_id!=title_id:
                await db.execute(update(CatalogueCredit).where(CatalogueCredit.work_id==work_id,
                    CatalogueCredit.provider.in_(('imdb', DATASET))).values(
                        attributes=CatalogueCredit.attributes.op('||')({'source_active':False}))
                    .execution_options(synchronize_session=False))
                await db.delete(old)
                await db.flush()
                old=None
            if old:
                observed_at = (old.evidence or {}).get('identity_fetched_at')
                if observed_at and observed_at > (evidence.get('identity_fetched_at') or ''):
                    evidence = {**evidence, 'identity_fetched_at': observed_at}
                if source=='reviewed':
                    old.source=source
                    old.evidence=evidence
                elif old.source!='reviewed' and source in ('matched','wikidata'):
                    # Refresh only automatic evidence. The reviewed guard above
                    # and this independent check both preserve pinned decisions.
                    old.source=source
                    old.evidence=evidence
                binding=old
            else:
                binding=await catalogue.bind_identity(db,work_id,'imdb.title',title_id,source,evidence)
            if changed:
                await db.execute(update(MetadataSnapshot).where(MetadataSnapshot.provider=='imdb',
                    MetadataSnapshot.kind=='game_credit_job',MetadataSnapshot.entity_id==work_id)
                    .values(payload={},coverage={},expires_at=None,next_attempt_at=now(),lease_token=None,lease_until=None,
                        error_code=None,attempts=0).execution_options(synchronize_session=False))
            if mapping_changed:
                from core.game_principal_queue import enqueue
                await enqueue(db, [work_id])
                from core.game_imdb_enrichment import retry_unmapped
                await retry_unmapped(db,work_id)
                stamp=now();version={'revision':uuid.uuid4().hex}
                await db.execute(insert(MetadataSnapshot).values(provider='imdb',kind=BINDING_REVISION,external_id='current',
                    coverage=version,fetched_at=stamp).on_conflict_do_update(constraint='uq_catalogue_snapshot',
                        set_={'coverage':version,'fetched_at':stamp}))
            await db.commit()
            return {'status':'bound','binding':binding_view(binding)}
