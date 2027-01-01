"""One local, credential-free publisher. No application database or HTTP dependencies."""
import argparse
import hashlib
import json
from contextlib import closing
from pathlib import Path
import time

from core.igdb_bundles import local_bundle_evidence
from core.igdb_editions import edition_links
from core.game_types import EDITION_FIELDS, igdb_game_class
from core.igdb_publication import Evidence, index_capture
from core.mirror.admissions import candidates, mobile_restrictions, parent_policy, pending
from core.mirror.films import publish_films
from core.mirror.feed import SCOPES, atomic, publish
from core.mirror.store_platforms import REQUESTS, RESULTS, reference
from scripts.publish_igdb_links import build, readonly


def fingerprint(paths):
    stats = []
    for path in paths:
        for file in (path, Path(str(path) + "-wal")):
            try:
                s = file.stat()
                stats.append((s.st_ino, s.st_size, s.st_mtime_ns))
            except FileNotFoundError:
                if file == path:
                    raise
                stats.append(None)
    return hashlib.sha256(json.dumps(stats).encode()).hexdigest()


def unrelated_store_replay(evidence, gid, ref):
    """A missing checksum on an unchanged non-Steam identity proves nothing about Steam."""
    db = evidence.inbox
    item = evidence.changes.get(("external_games", ref)) or {}
    source = item.get("external_game_source")
    if (type(source) is not int or source <= 1 or item.get("game") != gid or not item.get("uid")
            or pending(db, "external_games", ref)
            or evidence.state.execute("SELECT 1 FROM binding WHERE ref=?", (ref,)).fetchone()):
        return False
    rows = db.execute("""SELECT u.reason,u.evidence FROM unresolved u JOIN observation o USING(endpoint,native)
        WHERE u.endpoint='external_games' AND u.native=? AND o.stamp>0 AND o.checksum<>'' AND NOT o.blocked""",
                      (ref,)).fetchall()
    if len(rows) != 1 or rows[0][0] != "missing_checksum":
        return False
    events = json.loads(rows[0][1])
    if not isinstance(events, list) or not events:
        return False
    for event in events:
        if (not isinstance(event, list) or len(event) != 2 or event[0] not in (1, 2)
                or not isinstance(event[1], dict)):
            return False
        for key in ("game", "external_game_source", "uid"):
            value = event[1].get(key)
            if type(value) is not type(item[key]) or value != item[key]:
                return False
    return True


def reviewed_steam(evidence, gid):
    """Only direct Steam evidence from an otherwise held overlay-only root."""
    db = evidence.inbox
    reasons = {r for r, in db.execute(
        "SELECT reason FROM unresolved WHERE endpoint='games' AND native=?", (gid,))}
    if not reasons or reasons - {"verify_cover", "verify_membership", "omitted_fields", "new_game_hold"}:
        return None
    row = db.execute("""SELECT o.data FROM observation o JOIN field_time f USING(endpoint,native,stamp)
        WHERE o.endpoint='games' AND o.native=? AND f.field='external_games' AND o.stamp>0
        AND o.scope='eligible' AND NOT o.blocked AND o.checksum<>''""", (gid,)).fetchone()
    if not row:
        return None
    game = json.loads(row[0])
    if igdb_game_class(game) != "game" or game.get("version_parent") or game.get("parent_game"):
        return None
    # A partial membership merge does not advance the external_games clock.
    # Require exactly one current direct reference, not a bundle or cached URL.
    refs = game.get("external_games") or []
    if any(type(ref) is not int or ref <= 0 or (
            ("external_games", ref) in evidence.pending and not unrelated_store_replay(evidence, gid, ref))
           for ref in refs):
        return None
    direct = [(ref, child) for ref in refs if (child := evidence.changes.get(("external_games", ref)))
              and child.get("game") == gid and child.get("external_game_source") == 1]
    if len(direct) != 1:
        return None
    ref, child = direct[0]
    app = str(child.get("uid"))
    if not db.execute("""SELECT 1 FROM observation WHERE endpoint='external_games' AND native=?
                       AND stamp>0 AND checksum<>'' AND NOT blocked""", (ref,)).fetchone():
        return None
    if evidence.state.execute("SELECT 1 FROM binding WHERE app=? OR ref=? LIMIT 1", (app, ref)).fetchone():
        return None
    if evidence.bindings(gid, game, {}) == {app} and len(app) <= 10 and int(app) <= 4294967295:
        return app
    return None


def igdb(out, emit, capture, inbox, cache):
    import sqlite3
    with closing(readonly(capture)) as games, closing(readonly(inbox)) as receipts, \
            closing(sqlite3.connect(cache)) as state:
        games.execute("BEGIN")
        index_capture(state, games, str(capture.stat().st_mtime_ns))
        state.execute("CREATE INDEX IF NOT EXISTS by_ref ON binding(ref)")
        receipts.execute("BEGIN")
        epoch, = receipts.execute("SELECT epoch FROM generation").fetchone()
        out.execute("CREATE TABLE waterline(epoch INTEGER)")
        out.execute("INSERT INTO waterline VALUES(?)", (epoch,))
        if any(name == "prior" for _, name, _ in out.execute("PRAGMA database_list")):
            if epoch < out.execute("SELECT epoch FROM prior.waterline").fetchone()[0]:
                raise ValueError("Restored IGDB inbox requires reconciliation")
        build(out, games, state, receipts)
        evidence = Evidence(state, receipts)
        pending = set()
        pending.update(gid for gid, in receipts.execute(
            "SELECT native FROM unresolved WHERE endpoint='games' AND reason<>'new_game_hold'"))
        in_flight = {gid for table in ("work", "source_change") for gid, in receipts.execute(
            f"SELECT native FROM {table} WHERE endpoint='games'")}
        receipts.execute("CREATE TEMP TABLE candidates(id INTEGER PRIMARY KEY)")
        receipts.executemany("INSERT INTO candidates VALUES(?)", games.execute("SELECT id FROM games"))
        receipts.execute("""INSERT OR IGNORE INTO candidates
            SELECT native FROM observation WHERE endpoint='games' AND scope='eligible' AND NOT blocked""")
        for gid, in receipts.execute("SELECT id FROM candidates ORDER BY id"):
            if gid in in_flight:
                continue
            row = games.execute("SELECT facts FROM games WHERE id=?", (gid,)).fetchone()
            if gid in pending:
                if not row and (app_id := reviewed_steam(evidence, gid)):
                    emit(f"igdb.game:{gid}", {"op": "steam_only", "steam": app_id})
                continue
            raw = json.loads(row[0]) if row else {}
            attrs, apps = evidence.project(gid, raw)
            if not attrs:
                continue
            # Wire format carries image identifiers, never arbitrary URLs or raw responses.
            fields = {k: [url.rsplit("/", 1)[1][:-4] for url in attrs[k]]
                      for k in ("artwork", "scene_artwork")}
            fields["igdb_artwork_state"] = attrs["igdb_artwork_state"]
            fields["artwork_policy_version"] = attrs["artwork_policy_version"]
            app = out.execute("SELECT app FROM apps WHERE id=?", (gid,)).fetchone()
            body = {"op": "project", "fields": fields, "steam": app[0] if app and apps == {app[0]} else None}
            parent = raw.get("version_parent")
            if type(parent) is int and parent > 0 and parent != gid and not body["steam"]:
                observation = receipts.execute(
                    "SELECT data FROM observation WHERE endpoint='games' AND native=?", (gid,)).fetchone()
                if not observation or json.loads(observation[0]).get("version_parent", parent) == parent:
                    body["version_parent"] = str(parent)
            emit(f"igdb.game:{gid}", body)


def editions(out, emit, capture, inbox, reviews=None):
    """Emit one explicit, unambiguous original per child. Never infer by title."""
    with closing(readonly(capture)) as games, closing(readonly(inbox)) as receipts:
        games.execute("BEGIN")
        receipts.execute("BEGIN")
        epoch, = receipts.execute("SELECT epoch FROM generation").fetchone()
        out.execute("CREATE TABLE waterline(epoch INTEGER)")
        out.execute("INSERT INTO waterline VALUES(?)", (epoch,))
        if any(name == "prior" for _, name, _ in out.execute("PRAGMA database_list")):
            if epoch < out.execute("SELECT epoch FROM prior.waterline").fetchone()[0]:
                raise ValueError("Restored IGDB inbox requires reconciliation")
        pending = set()
        for table in ("work", "source_change"):
            pending.update(gid for gid, in receipts.execute(
                f"SELECT native FROM {table} WHERE endpoint='games'"))
        pending.update(gid for gid, in receipts.execute(
            "SELECT native FROM unresolved WHERE endpoint='games' AND reason NOT IN ('verify_cover','omitted_fields')"))
        candidates = set()
        for rows in (games.execute("SELECT id,facts FROM games"),
                     receipts.execute("SELECT native,data FROM observation WHERE endpoint='games' AND NOT blocked")):
            for gid, raw in rows:
                game = json.loads(raw)
                if igdb_game_class(game) in EDITION_FIELDS.values() or any(game.get(k) for k in EDITION_FIELDS):
                    candidates.add(gid)
        keys = sorted(candidates - pending)
        links = {}
        for start in range(0, len(keys), 256):
            for (child, parent, kind), dates in edition_links(games, receipts, keys[start:start + 256]).items():
                if int(child) in pending or int(parent) in pending:
                    continue
                links.setdefault(child, {})[parent, kind] = dates
        requests = {}
        for child, matches in sorted(links.items()):
            if len(matches) == 1:
                ((parent, kind), dates), = matches.items()
                policy = parent_policy(games, receipts, int(parent), reviews)
                if policy == "awaiting_platform":
                    row = games.execute("SELECT facts FROM games WHERE id=?", (int(parent),)).fetchone()
                    if row and (ref := reference(json.loads(row[0]))):
                        requests[parent] = ref
                emit("igdb.game:" + child, dict(op="project", parent=parent, edition=kind, dates=dates,
                     parent_policy=policy))
        if REQUESTS.is_dir():
            atomic(REQUESTS / "parents.json", requests)


def bundles(games, inbox, emit):
    blocked = {gid for table in ("work", "source_change") for gid, in inbox.execute(
        f"SELECT native FROM {table} WHERE endpoint='games'")}
    blocked.update(gid for gid, in inbox.execute("""SELECT native FROM unresolved WHERE endpoint='games'
        AND reason NOT IN ('verify_cover','omitted_fields','new_game_hold')"""))
    keys = {gid for gid, in games.execute("""SELECT id FROM games WHERE instr(facts,'"bundles"')>0""")}
    keys.update(gid for gid, in inbox.execute("""SELECT native FROM observation
        WHERE endpoint='games' AND NOT blocked AND instr(data,'"bundles"')>0"""))
    keys = sorted(keys - blocked)
    for start in range(0, len(keys), 256):
        for native, (source, _) in local_bundle_evidence(games, inbox, keys[start:start + 256]).items():
            if int(source["steam_bundle_id"]) not in blocked:
                emit("igdb.game:" + native, dict(op="project", **source))


def screen(scope, out, emit, capture):
    # Only current, verified title facts. Never export credentials, user tables,
    # unverified cross-references, provider responses or internal catalogue IDs.
    tmdb = scope == "tmdb.titles"
    with closing(readonly(capture)) as db:
        db.execute("BEGIN")
        rows = db.execute("""SELECT d.kind,d.native,d.facts,d.observed,d.expires
            FROM detail d NOT INDEXED JOIN verified_projection v USING(kind,native,observed,digest)
            WHERE d.expires > ?""", (int(time.time()) + 86400,)) if tmdb else db.execute(
            "SELECT kind,id,facts,NULL,NULL FROM title_facts")
        for kind, native, facts, observed, expires in rows:
            kind = "movie" if kind == "movies" else kind
            raw = json.loads(facts)
            if kind not in ("series", "movie") or raw.get("id") != native:
                raise ValueError("Wrong screen identity")
            fields = {"name": raw.get("title") or raw.get("name"), "description": raw.get("overview")}
            fields = {k: v for k, v in fields.items() if isinstance(v, str) and v.strip() and len(v) <= (500 if k == "name" else 8192)}
            if fields:
                emit(f"{scope.split('.')[0]}.{kind}:{native}", dict(op="project", fields=fields,
                     observed=observed if tmdb else raw.get("lastUpdated"), expires=expires))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("scope", choices=sorted(SCOPES))
    parser.add_argument("--owner", required=True, type=int)
    parser.add_argument("--capture", type=Path, required=True)
    parser.add_argument("--inbox", type=Path)
    parser.add_argument("--root", type=Path, required=True)
    parser.add_argument("--force", action="store_true")
    args = parser.parse_args()
    paths = [args.capture]
    if args.scope.startswith("igdb."):
        if not args.inbox:
            parser.error("IGDB requires the ordered receipts inbox")
        paths.append(args.inbox)
    root = args.root / args.scope
    reviews, proofs = {}, {}
    if args.scope in ("igdb.editions", "igdb.admissions"):
        review = args.root / "content-review.json"
        if review.is_file():
            paths.append(review)
            reviews = json.loads(review.read_text())
        if args.scope == "igdb.admissions" and RESULTS.is_file():
            paths.append(RESULTS)
            proofs = json.loads(RESULTS.read_text())
    source = fingerprint(paths)
    if proofs:
        source += "-" + str(int(time.time()) // 3600)
    def project(out, emit):
        if args.scope in ("igdb.admissions", "igdb.bundles"):
            with closing(readonly(args.capture)) as games, closing(readonly(args.inbox)) as receipts:
                games.execute("BEGIN")
                receipts.execute("BEGIN")
                epoch, = receipts.execute("SELECT epoch FROM generation").fetchone()
                out.execute("CREATE TABLE waterline(epoch INTEGER)")
                out.execute("INSERT INTO waterline VALUES(?)", (epoch,))
                if any(name == "prior" for _, name, _ in out.execute("PRAGMA database_list")):
                    if epoch < out.execute("SELECT epoch FROM prior.waterline").fetchone()[0]:
                        raise ValueError("Restored IGDB inbox requires reconciliation")
                if args.scope == "igdb.admissions":
                    requests = {}
                    candidates(games, receipts, emit, proofs, reviews, requests)
                    mobile_restrictions(receipts, emit, out)
                    if REQUESTS.is_dir():
                        atomic(REQUESTS / "announcements.json", requests)
                else:
                    bundles(games, receipts, emit)
        elif args.scope == "tmdb.films":
            with closing(readonly(args.capture)) as source_db:
                source_db.execute("BEGIN")
                publish_films(source_db, out, emit)
        elif args.scope == "igdb.media":
            igdb(out, emit, args.capture, args.inbox, args.root / "bindings.db")
        elif args.scope == "igdb.editions":
            editions(out, emit, args.capture, args.inbox, reviews)
        else:
            screen(args.scope, out, emit, args.capture)
    count = publish(root, args.scope, args.owner, source, project, force=args.force)
    print(args.scope, "records", count)


if __name__ == "__main__":
    main()
