"""Partial, typed IGDB observations. No publishing or mapper dispatch."""
import json
import re
from core.game_types import game_platforms, mobile_only, igdb_game_class, INDEPENDENT
from core.game_content import erotic_game
from edges import native,DIRECT,CHILDREN

SCALAR={'name','slug','summary','first_release_date','rating','rating_count','total_rating',
        'total_rating_count','aggregated_rating','aggregated_rating_count','hypes'}
SINGLES={'game_type','game_status','cover','parent_game','version_parent'}
REFERENCES=(set(DIRECT)-{'games','companies','date_formats','platform_families','external_game_sources'})|{'keywords'}

def valid_id(v):
    return type(v) is int and 0<v<2**63

def flat(old):
    fields={}
    for k,v in old.items():
        if k in SCALAR:
            fields[k]=v
        elif k in REFERENCES:
            fields[k]=[native(i) for i in v] if isinstance(v,list) else native(v)
    return fields

def classify(game,old):
    # No vote or popularity minimum for catalogue admission.
    if not game.get('name') or igdb_game_class(game)=='unknown':
        return 'unknown'
    if erotic_game(game):
        return 'excluded'
    if game.get('version_parent') or igdb_game_class(game) not in INDEPENDENT-{'port','bundle'}:
        return 'dependency'
    raw=dict(game,platforms=[dict(id=v) for v in game.get('platforms',[])])
    ports={native(port):port for port in old.get('ports',[]) if isinstance(port,dict)}
    raw['ports']=[ports[p] for p in game.get('ports',[]) if p in ports]
    if game_platforms(raw):
        return 'eligible'
    if set(game.get('ports',[]))-ports.keys():
        return 'unknown'
    return 'excluded' if mobile_only(raw) else 'unknown'

def value_ok(k,v):
    if k=='animated':
        return type(v) is bool
    if k in ('image_type','artwork_type'):
        return type(v) is int and 0<=v<2**31
    if k in ('name','slug','summary','uid','image_id','type','status_text'):
        return isinstance(v,str) and bool(v.strip()) and (k!='image_id' or bool(re.fullmatch('[a-zA-Z0-9]{1,40}',v)))
    if k in ('rating','total_rating','aggregated_rating'):
        return type(v) in (float,int) and 0<=v<=100
    if k in ('game_type','game_status','date_format','rating_count','aggregated_rating_count','total_rating_count','hypes','category'):
        return type(v) is int and 0<=v<2**63
    if k in ('developer','publisher','porting','supporting'):
        return type(v) is bool
    if k in ('first_release_date','date'):
        return type(v) is int and abs(v)<2**62
    if k in (REFERENCES-SINGLES)|{'games'}:
        return isinstance(v,list) and all(valid_id(x) for x in v)
    return valid_id(v)

def ranked(ids,gid):
    return isinstance(ids,list) and len(ids)==10 and all(valid_id(x) for x in ids) and len(set(ids))==10 and gid not in ids

def compatible(merged,patch):
    # Same-second receipts cannot replace any established value or renew field clocks.
    for k in patch.keys() & merged.keys():
        a,b=merged[k],patch[k]
        if a==b:continue
        if not isinstance(a,list) or not isinstance(b,list):return False
        if k=='external_games' and set(a)<=set(b):continue
        if k=='similar_games' or set(a)!=set(b):return False
    return True

def evaluate(key,old,prior,events):
    endpoint,gid=key
    game=endpoint=='games'
    previous,stamp,checksum,blocked=prior if prior else (
        flat(old) if game else {},old.get('updated_at',0),old.get('checksum'),False)
    merged=previous.copy()
    reasons=set()
    observed={}
    targets=set()
    if blocked:
        reasons.add('pending_removal')
    for operation,obj in events:
        if operation&4:
            blocked=True
            reasons.add('pending_removal')
            continue
        if not obj:
            reasons.add('missing_payload')
            continue
        if not game:
            targets.update(v for v in [obj.get('game'),*(obj.get('games') if isinstance(obj.get('games'),list) else [])] if valid_id(v))
        digest=obj.get('checksum')
        when=obj.get('updated_at')
        if not isinstance(digest,str) or not digest:
            reasons.add('missing_checksum')
            continue
        if when is not None and not valid_id(when):
            reasons.add('invalid_time')
            continue
        if when and when<stamp:
            reasons.add('out_of_order')
            continue
        if blocked:
            continue
        if game and (not when or not obj.get('name')):
            reasons.add('partial_game')
            continue
        patch={k:v for k,v in obj.items() if k not in ('checksum','updated_at')}
        if not patch or any(not value_ok(k,v) for k,v in patch.items()):
            reasons.add('incomplete_fields')
            continue
        if checksum and digest!=checksum and (not when or when==stamp):
            # A provider checksum may change without any change in the
            # approved cover projection. Keep the prior ordering and clocks.
            if (endpoint=='covers' and operation==2 and json.dumps(patch,sort_keys=True)==json.dumps(merged,sort_keys=True)
                    and valid_id(patch.get('game')) and patch.get('image_id')):
                continue
            if game and when and compatible(merged,patch):
                # External references are IDs only, never verified store bindings.
                if 'external_games' in patch and set(patch['external_games'])-set(merged.get('external_games',[])):
                    merged['external_games']=patch['external_games']
                continue
            reasons.add('ambiguous_order')
            continue
        if digest==checksum and any(k in merged and merged[k]!=v for k,v in patch.items()):
            reasons.add('inconsistent_digest')
            continue
        incomplete=set()
        if game:
            targets.update(v for k in ('parent_game','version_parent') if (v:=merged.get(k)))
            for k in REFERENCES & patch.keys() & merged.keys():
                if k=='similar_games' and ranked(patch[k],gid):
                    continue
                if isinstance(merged[k],list) and set(merged[k])-set(patch[k]):
                    # Partial lists cannot withdraw existing relationships.
                    patch[k]=sorted(set(merged[k])|set(patch[k]))
                    incomplete.add(k)
                    reasons.add('verify_membership')
            if merged.keys()-patch.keys():
                reasons.add('omitted_fields')
            if 'cover' in patch and patch['cover']!=merged.get('cover'):
                reasons.add('verify_cover')
        else:
            targets.update(v for v in [merged.get('game'),*merged.get('games',[])] if valid_id(v))
        merged.update(patch)
        observed.update(dict.fromkeys(patch.keys()-incomplete,when or 0))
        stamp=when or stamp
        checksum=digest
    if endpoint=='release_dates' and not merged.get('date') and not merged.get('y'):
        reasons.add('missing_release_date')
    if game:
        targets.add(gid)
        targets.update(v for k in ('parent_game','version_parent') if (v:=merged.get(k)))
        scope=classify(merged,old)
        if scope=='unknown':
            reasons.add('unknown_eligibility')
        if not old:
            reasons.add('new_game_hold')
    else:
        scope='dependency'
        targets.update(v for v in [merged.get('game'),*merged.get('games',[])] if valid_id(v))
    changed={k for k in merged if previous.get(k)!=merged[k]}
    if game:
        changed={k for k in changed if k not in REFERENCES or k=='similar_games' or not isinstance(merged[k],list)
            or k not in previous or set(previous[k])!=set(merged[k])}
    if game:
        for field in CHILDREN:
            if field=='similar_games':continue
            if field in changed:
                targets.update(previous.get(field,[]))
                targets.update(merged.get(field,[]))
    return dict(data=merged,stamp=stamp,checksum=checksum,blocked=blocked,scope=scope,
        changed=changed,reasons=reasons,targets=targets,observed=observed)
