"""One local transaction per bounded group. No remote database or provider reads."""
from collections import Counter
import json

from sqlalchemy import func, select, text, tuple_
from sqlalchemy.exc import IntegrityError

from core import catalogue
from core.igdb_bundles import LOCAL_BUNDLE_MEMBER_CLASSES
from core.igdb_publication import publication
from core.game_types import mobile_only
from core.mirror.admit import admit, update_platforms
from core.mirror.film_consumer import film, receipts
from core.mirror.contracts import STREAMS, decode
from models.catalogue import CatalogueEntity as E, CatalogueIdentity as I, CatalogueRelationship as R

SIZE = 192


def ensure_forward(state, meta):
    if (meta["owner"] < state["owner"] or meta["generation"] < state["generation"]
            or meta["high"] < state["high"] or
            (meta["generation"] == state["generation"] and state["checksum"] != meta["sha256"])):
        raise ValueError("Restored or forked snapshot")


def gallery(work, fields):
    attrs = dict(fields)
    for k in ("artwork", "scene_artwork"):
        attrs[k] = [f"https://images.igdb.com/igdb/image/upload/t_thumb/{image}.jpg"
                    for image in fields[k]]
    patch, _ = publication(work, attrs, set())
    # publication may also derive a partial flag from surviving local artwork.
    return {k: v for k, v in patch.items()
            if "attributes." + k not in work.protected_fields
            and work.field_sources.get("attributes." + k) in (None, "igdb")}


async def project(db, stream, rows, apply, feed=None):
    records = {}
    stats = Counter()
    held = []
    for key, seq, encoded in rows:
        kind, native, body = decode(STREAMS[stream], key, encoded)
        namespace = key.split(":")[0]
        catalogue.validate_identity(namespace, native, kind)
        if (body["op"] == "suspend" or (stream == "steam" and not body["steam"])
                or (stream == "gallery" and body["op"] == "steam_only")):
            stats["suspended"] += 1
            continue
        records[namespace, native] = (key, seq, kind, body)
    required = set(records)
    if stream == "gallery":
        required.update(("igdb.game", b["version_parent"]) for _, _, _, b in records.values()
                        if "version_parent" in b)
    if stream == "editions":
        required.update(("igdb.game", b["parent"]) for _, _, _, b in records.values())
    if stream == "admissions":
        required.update(("igdb.game", str(b["fields"]["parent_game"])) for _, _, _, b in records.values()
                        if "parent_game" in b["fields"])
    query = select(I.namespace, I.external_id, E).join(E, I.entity_id == E.id).where(
        tuple_(I.namespace, I.external_id).in_(sorted(required))).order_by(E.id)
    if apply:
        query = query.with_for_update(of=E)
    works = {(ns, native): work for ns, native, work in await db.execute(query)} if records else {}
    observed = await receipts(db, records) if stream == "films" and records else {}
    parents = {}
    if stream == "editions" and works:
        for edge in await db.scalars(select(R).where(R.source_id.in_({w.id for w in works.values()}),
                                                     R.relation == "version")):
            parents.setdefault(edge.source_id, set()).add(edge.target_id)
    apps, installed = {}, set()
    if stream == "steam" and records:
        candidates = [b["steam"] for _, _, _, b in records.values()]
        ids = {w.id for w in works.values()}
        for app, owner in await db.execute(select(I.external_id, I.entity_id).where(
                I.namespace == "steam.app", (I.external_id.in_(candidates) | I.entity_id.in_(ids)))):
            apps[app] = owner
            installed.add(owner)
    if stream == "bundles" and works:
        installed.update(await db.scalars(select(I.entity_id).where(
            I.namespace == "steam.app", I.entity_id.in_({w.id for w in works.values()}))))
    for (ns, native), (key, seq, kind, body) in records.items():
        work = works.get((ns, native))
        reason = None
        if stream == "films" and work and work.kind != "movie":
            reason = "wrong_kind"
        elif stream == "films" and work and (work.attributes.get("source_active") is False
                                               or str(work.attributes.get("tmdb_id") or native) != native):
            reason = "inactive_or_alias"
        elif stream == "films":
            outcome = await film(db, feed, native, body, work, observed.get(native), apply)
            if outcome in {"changed", "unchanged", "newer_local"}:
                stats[outcome] += 1
                continue
            reason = outcome
        elif not work and body["op"] == "mobile_only":
            stats["outside_local_catalogue"] += 1
            continue
        elif not work and stream == "admissions":
            reason = await admit(db, native, body, works, apply)
            if reason == "changed":
                stats[reason] += 1
                continue
        elif not work:
            # This subscription enriches admitted works only. A second cursor
            # revisits identities admitted after the initial inventory.
            stats["outside_local_catalogue"] += 1
            continue
        elif work.kind != kind:
            reason = "wrong_kind"
        elif str(work.attributes.get(ns.split(".")[0] + "_id") or native) != native:
            parent = body.get("version_parent")
            if (stream == "gallery" and parent and parent == str(work.attributes.get("igdb_id"))
                    and works.get((ns, parent)) is work):
                stats["verified_version_alias"] += 1
            else:
                reason = "alias"
        elif work.attributes.get("source_active") is False or work.attributes.get("igdb_deleted"):
            stats["inactive"] += 1
            continue
        elif stream == "bundles":
            field = "attributes.igdb_edition_sources"
            source = {k: v for k, v in body.items() if k != "op"}
            previous = work.attributes.get("igdb_edition_sources") or {}
            if (work.id in installed or work.attributes.get("version_parent")
                    or work.attributes.get("game_class") not in LOCAL_BUNDLE_MEMBER_CLASSES
                    or field in work.protected_fields or work.field_sources.get(field) not in (None, "igdb")):
                stats["protected"] += 1
            elif any(k in previous and previous[k] != v for k, v in source.items()):
                reason = "conflicting_bundle"
            elif previous.items() >= source.items():
                stats["unchanged"] += 1
            else:
                if apply:
                    work.attributes = {**work.attributes, "igdb_edition_sources": {**previous, **source}}
                    work.field_sources = {**work.field_sources, field: "igdb"}
                stats["changed"] += 1
        elif stream == "admissions":
            stats[update_platforms(work, body, apply)] += 1
        elif stream == "editions":
            target = works.get((ns, body["parent"]))
            attrs = work.attributes
            proof = attrs.get("igdb_parent_game") or (attrs.get("igdb_edition_sources") or {}).get("parent_igdb_id")
            existing = parents.get(work.id, set())
            if (not target and (attrs.get("version_parent") or attrs.get("game_class") != body["edition"]
                                or mobile_only(attrs) or (proof and str(proof) != body["parent"]) or existing)):
                reason = "conflicting_parent"
            elif not target and body.get("parent_policy") in {"excluded", "dependency"}:
                stats["outside_parent_scope"] += 1
            elif not target:
                reason = "waiting_platform" if body.get("parent_policy") == "awaiting_platform" else "missing_parent"
            elif (target.kind != "game" or target.id == work.id
                  or str(target.attributes.get("igdb_id") or body["parent"]) != body["parent"]
                  or target.attributes.get("igdb_deleted") or target.attributes.get("source_active") is False
                  or target.attributes.get("version_parent") or attrs.get("version_parent")
                  or attrs.get("game_class") != body["edition"] or mobile_only(attrs)
                  or (proof and str(proof) != body["parent"]) or existing - {target.id}):
                reason = "conflicting_parent"
            elif existing:
                stats["unchanged"] += 1
            elif any({"version", "relationships", "relationships.version"} & set(w.protected_fields)
                     for w in (work, target)):
                stats["protected"] += 1
            else:
                if apply:
                    async with db.begin_nested():
                        db.add(R(source_id=work.id, target_id=target.id, relation="version", provider="igdb",
                                 attributes={"edition_type": body["edition"], "mirror_edition": True,
                                             "source_active": True, **body["dates"]}))
                        await db.flush()
                parents[work.id] = {target.id}
                stats["changed"] += 1
        elif stream == "steam":
            app = catalogue.validate_identity("steam.app", body["steam"], "game")
            _, allowed = publication(work, {}, {app})
            if body["op"] == "steam_only" and (work.attributes.get("game_class") != "game"
                                                 or work.attributes.get("version_parent")):
                reason = "conflicting_class"
            elif apps.get(app) == work.id:
                stats["unchanged"] += 1
            elif app in apps or work.id in installed:
                reason = "conflicting_binding"
            elif not allowed:
                stats["protected"] += 1
            else:
                if apply:
                    try:
                        async with db.begin_nested():
                            await catalogue.bind_identity(db, work.id, "steam.app", app, "igdb",
                                {"cross_reference": {"namespace": ns, "external_id": native}})
                    except (catalogue.IdentityConflict, IntegrityError) as exc:
                        if isinstance(exc, IntegrityError) and exc.orig.sqlstate != "23505":
                            raise
                        reason = "conflicting_binding"
                if not reason:
                    installed.add(work.id)
                    apps[app] = work.id
                    stats["changed"] += 1
        elif stream == "gallery":
            patch = gallery(work, body["fields"])
            if apply and patch:
                work.attributes = {**work.attributes, **patch}
                work.field_sources = {**work.field_sources, **{"attributes." + k: "igdb" for k in patch}}
            stats["changed" if patch else "unchanged"] += 1
        else:
            # Screen caches have historically been partial. Fill missing fields
            # only, never roll back a newer or reviewed title on either deployment.
            patch = {k: v for k, v in body["fields"].items() if not getattr(work, k)
                     and k not in work.protected_fields and not work.field_sources.get(k)}
            if apply and patch:
                catalogue.merge_fields(work, patch, stream)
            stats["changed" if patch else "unchanged"] += 1
        if reason:
            stats[reason] += 1
            held.append(dict(key=key, seq=seq, reason=reason,
                             evidence=json.dumps(body if kind == "game" else {"observed": body["observed"]})))
    if sum(stats.values()) != len(rows):
        raise ValueError("Incomplete mirror accounting")
    if apply and rows:
        await db.flush()
        await db.execute(text("""DELETE FROM mirror_holds WHERE stream=:stream
            AND key=ANY(CAST(:keys AS text[])) AND NOT key=ANY(CAST(:held AS text[]))"""),
            dict(stream=stream, keys=[r[0] for r in rows], held=[h["key"] for h in held]))
        if held:
            await db.execute(text("""INSERT INTO mirror_holds(stream,key,seq,reason,evidence)
                VALUES(:stream,:key,:seq,:reason,CAST(:evidence AS jsonb))
                ON CONFLICT(stream,key) DO UPDATE SET seq=excluded.seq, reason=excluded.reason,
                since=CASE WHEN (mirror_holds.seq,mirror_holds.reason) IS DISTINCT FROM
                    (excluded.seq,excluded.reason) THEN now() ELSE mirror_holds.since END,
                evidence=excluded.evidence,retried=now()"""), [dict(stream=stream, **h) for h in held])
    return stats


def lookup(feed, keys):
    if not keys:
        return []
    marks = ",".join("?" for _ in keys)
    return feed.execute(f"SELECT key,seq,body FROM records WHERE key IN ({marks}) ORDER BY seq", keys).fetchall()


async def known_movies(db, rows):
    return set(await db.scalars(select(I.external_id).where(
        I.namespace == "tmdb.movie", I.external_id.in_([r[0].split(":")[1] for r in rows]))))


async def batch(db, stream, meta, feed):
    """Caller owns the transaction. Never advance on a failed or partial write."""
    if STREAMS[stream] != meta["scope"]:
        raise ValueError("Wrong subscription")
    args = {"stream": stream}
    await db.execute(text("SET LOCAL lock_timeout='1500ms'"))
    await db.execute(text("SET LOCAL statement_timeout='15s'"))
    await db.execute(text("INSERT INTO mirror_delivery(stream) VALUES(:stream) ON CONFLICT DO NOTHING"), args)
    state = (await db.execute(text("SELECT * FROM mirror_delivery WHERE stream=:stream FOR UPDATE"), args)).mappings().one()
    ensure_forward(state, meta)
    cursor = state["cursor"]
    local = state["identity_cursor"]
    rows = feed.execute("SELECT key,seq,body FROM records WHERE seq>? ORDER BY seq LIMIT ?",
                        (cursor, 16 if stream == "admissions" else SIZE)).fetchall()
    if stream == "films" and rows:
        # Keep new movie graph publication within one work per transaction.
        known = await known_movies(db, rows)
        for index, row in enumerate(rows):
            if row[0].split(":")[1] not in known:
                rows = rows[:index + 1]
                break
    if not state["generation"]:
        await catalogue.write_lock(db)
        local = await db.scalar(select(func.max(I.id))) or 0
    done = False
    if rows:
        cursor = rows[-1][1]
    elif cursor != meta["high"]:
        raise ValueError("Missing mirror records")
    else:
        provider = meta["scope"].split(".")[0]
        namespaces = ["igdb.game"] if provider == "igdb" else [provider + ".movie", provider + ".series"]
        identities = (await db.execute(select(I.id, I.namespace, I.external_id).where(
            I.id > local, I.namespace.in_(namespaces)).order_by(I.id).limit(SIZE))).all()
        if identities:
            rows = lookup(feed, [ns + ":" + native for _, ns, native in identities])
            if stream == "editions":
                # A newly admitted original wakes its waiting children even if
                # their own feed sequences have not changed.
                parents = [native for _, _, native in identities]
                waiting = await db.scalars(text("""SELECT key FROM mirror_holds WHERE stream='editions'
                    AND evidence->>'parent'=ANY(CAST(:parents AS text[])) ORDER BY key LIMIT 192"""),
                    {"parents": parents})
                rows = lookup(feed, sorted({r[0] for r in rows} | set(waiting)))
            local = identities[-1][0]
        else:
            keys = list(await db.scalars(text("""SELECT key FROM mirror_holds WHERE stream=:stream
                AND retried < now()-interval '30 minutes' ORDER BY retried LIMIT 64"""), args))
            rows = lookup(feed, keys)
            done = True
            if stream == "films" and rows:
                # Retry existing titles together. At most one missing title
                # may create a new graph in this transaction.
                await catalogue.write_lock(db)
                known = await known_movies(db, rows)
                existing = [r for r in rows if r[0].split(":")[1] in known]
                missing = [r for r in rows if r[0].split(":")[1] not in known]
                rows = existing + missing[:1]
                done = len(keys) < 64 and len(missing) <= 1
    if rows:
        await catalogue.write_lock(db)
    stats = await project(db, stream, rows, True, feed)
    await db.execute(text("""UPDATE mirror_delivery SET owner=:owner, generation=:generation,
        checksum=:checksum, cursor=:cursor, high=:high, identity_cursor=:local, checked=now(),
        progressed=CASE WHEN cursor<>:cursor OR identity_cursor<>:local THEN now() ELSE progressed END,
        stats=CASE WHEN :has_rows THEN CAST(:stats AS jsonb) ELSE stats END WHERE stream=:stream"""),
        dict(stream=stream, owner=meta["owner"], generation=meta["generation"], checksum=meta["sha256"],
             cursor=cursor, high=meta["high"], local=local, has_rows=bool(rows), stats=json.dumps(stats)))
    return stats, done
