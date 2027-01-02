"""Private IGDB source admission against a read-only beta identity snapshot."""
from collections import Counter, defaultdict
from contextlib import closing
import hashlib
import json
from pathlib import Path
import sqlite3

from core.catalogue_normalize import igdb_steam_identities
from core.game_content import erotic_game
from core.game_types import INDEPENDENT, game_platforms, igdb_game_class, mobile_only

ROOT = Path(__file__).resolve().parent
STAGED = ROOT.parent / '3.1.2-igdb-capture-v1' / 'capture.sqlite3'


def bindings(path):
    owners = {}
    igdb_by_owner = defaultdict(set)
    with path.open() as stream:
        for line in stream:
            namespace, native, owner, kind = json.loads(line)
            if (namespace not in {'igdb.game', 'steam.app'} or not isinstance(native,str)
                    or not native.isdecimal() or type(owner) is not int or owner <= 0):
                raise ValueError('Malformed beta identity snapshot')
            binding = (namespace, native)
            if binding in owners:
                raise ValueError('Repeated beta identity')
            owners[binding] = (owner,kind)
            if namespace == 'igdb.game':
                igdb_by_owner[owner].add(native)
    if not owners:
        raise ValueError('Empty beta identity snapshot')
    return owners, igdb_by_owner


def scope(raw):
    kind = igdb_game_class(raw)
    if erotic_game(raw) or mobile_only(raw):
        return 'excluded'
    if raw.get('version_parent') is not None or kind not in INDEPENDENT - {'port','bundle'}:
        return 'dependency_or_unresolved'
    if not game_platforms(raw):
        return 'missing_platform_evidence'
    return 'eligible'


def decide(native, ids, claims, owners, igdb_by_owner):
    direct = owners.get(('igdb.game',native))
    keys = [('steam.app', value) for value in ids]
    cross = {owners[key] for key in keys if key in owners}
    references = len(ids) > 0
    ambiguous = any(claims[value] > 1 for value in ids)
    destinations = {target for target,kind in cross}
    if ((direct and direct[1] != 'game') or any(kind!='game' for _,kind in cross)
            or len(destinations)>1 or (direct and destinations - {direct[0]})):
        return 'identity_conflict',None
    if direct:
        return ('existing_native_review_steam' if ambiguous else 'existing_native'),direct[0]
    if ambiguous:
        return 'shared_steam_claim',None
    if destinations:
        owner = destinations.pop()
        if igdb_by_owner.get(owner):
            return 'steam_points_to_other_igdb',None
        return 'existing_steam_review',owner
    return ('new_native_with_steam' if references else 'new_native'),None


def digest(path):
    with path.open('rb') as stream:
        return hashlib.file_digest(stream,'sha256').hexdigest()


def run():
    export=ROOT/'beta-bindings.ndjson'
    owners, native_owners=bindings(export)
    claims = Counter()
    candidates = []
    counts = Counter()
    with closing(sqlite3.connect(STAGED.as_uri()+'?mode=ro', uri=True, timeout=1)) as source:
        source.execute('BEGIN')
        cursors = dict(source.execute("SELECT lane,done FROM cursor WHERE lane LIKE 'baseline%'"))
        if not cursors.get('baseline') or not all(cursors.values()):
            raise ValueError('IGDB baseline is incomplete')
        for native, signature, facts in source.execute('SELECT id,digest,facts FROM games ORDER BY id'):
            raw=json.loads(facts)
            if raw.get('id')!=native:
                raise ValueError('Staged identity disagrees with source row')
            state = scope(raw)
            ids = ()
            if state == 'eligible':
                ids = tuple(sorted({binding['external_id'] for binding in igdb_steam_identities(raw)}))
                claims.update(ids)
            candidates.append((native, signature, state, ids))
    target = ROOT/'admission.sqlite3'
    temporary = ROOT/'admission.pending.sqlite3'
    if temporary.exists():
        raise ValueError('Unfinished admission artifact needs inspection')
    with closing(sqlite3.connect(temporary)) as db:
        db.execute('PRAGMA synchronous=FULL')
        db.execute('CREATE TABLE decisions (native INTEGER PRIMARY KEY, digest TEXT NOT NULL, state TEXT NOT NULL, mapped INTEGER)')
        with db:
            def decisions():
                for native, signature, state, ids in candidates:
                    mapped = None
                    if state == 'eligible':
                        state,mapped=decide(str(native),ids,claims,owners,native_owners)
                    counts[state]+=1
                    yield native,signature,state,mapped
            db.executemany('INSERT INTO decisions VALUES (?,?,?,?)', decisions())
        if db.execute('PRAGMA quick_check').fetchall()!=[('ok',)]:
            raise ValueError('Admission artifact failed SQLite integrity check')
        if db.execute('SELECT count(*) FROM decisions').fetchone()[0] != len(candidates):
            raise ValueError('Admission artifact failed coverage check')
    temporary.replace(target)
    stats=dict(coverage=dict(counts), beta_bindings=len(owners), staged=len(candidates),
               beta_snapshot_sha256=digest(export), admission_sha256=digest(target))
    (ROOT/'result.json').write_text(json.dumps(stats,sort_keys=True,indent=2))
    print(json.dumps(stats,sort_keys=True),flush=True)


if __name__ == '__main__':
    run()
