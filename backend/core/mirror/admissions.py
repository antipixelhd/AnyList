"""Native IGDB admissions from the verified overlay. No API or app database access."""
import json
import re
import time

from core.game_content import erotic_game
from core.mirror.store_platforms import TTL, reference
from core.game_types import INDEPENDENT, igdb_game_class, mobile_only, playable_child

TEXT = {"name": 500, "slug": 500, "summary": 32768}
COUNTS = {"rating_count", "hypes"}
FIELDS = set(TEXT) | COUNTS | {"game_type", "platforms", "themes", "parent_game",
                              "first_release_date", "total_rating"}
ALLOW = {"new_game_hold", "verify_cover", "verify_membership", "omitted_fields", "unknown_eligibility"}


def positive(value):
    return type(value) is int and 0 < value < 10**18


def parent_policy(games, inbox, native, reviews=None):
    """Classify missing endpoints without granting admission or guessing identity."""
    row = games.execute("SELECT facts FROM games WHERE id=?", (native,)).fetchone()
    raw = json.loads(row[0]) if row else {}
    obs = inbox.execute("SELECT blocked,scope,data FROM observation WHERE endpoint='games' AND native=?",
                        (native,)).fetchone()
    if obs:
        if obs[0]:
            return "unverified"
        raw.update(json.loads(obs[2]))
    if not raw or raw.get("id", native) != native:
        return "unverified"
    platforms = [p if isinstance(p, dict) else {"id": p} for p in raw.get("platforms") or []]
    kind = igdb_game_class(raw)
    if erotic_game(raw) or mobile_only({**raw, "platforms": platforms}):
        return "excluded"
    if kind == "unknown":
        return "unverified"
    if kind not in INDEPENDENT - {"port", "bundle"} or raw.get("version_parent"):
        return "dependency"
    if not platforms:
        review = (reviews or {}).get(str(native), {})
        if (not obs and review.get("updated", 0) > raw.get("updated_at", 0)
                and review.get("slug") == raw.get("slug") and review.get("mobile_only") is True):
            return "excluded"
        return "awaiting_platform" if kind == "game" and not raw.get("ports") else "unverified"
    return "eligible"


def valid(native, body):
    if body.get("op") == "mobile_only":
        fields = body.get("fields")
        return (set(body) == {"op", "fields", "observed"} and positive(body["observed"])
                and body["observed"] <= time.time() + 60 and isinstance(fields, dict)
                and set(fields) == {"platforms"} and isinstance(fields["platforms"], list)
                and all(map(positive, fields["platforms"]))
                and mobile_only({"platforms": [{"id": n} for n in fields["platforms"]]}))
    if (set(body) - {"parent_slug", "basis", "content_review"} != {"op", "revision", "observed", "fields", "image"} or body["op"] != "admit"
            or not positive(body["revision"]) or not positive(body["observed"])
            or body["observed"] > time.time() + 60):
        return False
    if "parent_slug" in body and (not isinstance(body["parent_slug"], str)
                                  or not re.fullmatch(r"[a-z0-9-]{1,500}", body["parent_slug"])):
        return False
    data = body["fields"]
    basis = body.get("basis", "igdb")
    if basis not in ("igdb", "announcement", "steam", "microsoft", "itch"):
        return False
    if "content_review" in body and (basis not in ("steam", "microsoft", "itch")
            or not positive(body["content_review"]) or body["content_review"] > time.time() + 60):
        return False
    if (not isinstance(data, dict) or set(data) - FIELDS
            or not {"game_type", "name", "slug", "platforms"} <= data.keys()
            or ("themes" not in data and "content_review" not in body)):
        return False
    for key, value in data.items():
        if key in TEXT and (not isinstance(value, str) or not value.strip() or "\0" in value
                            or len(value) > TEXT[key]):
            return False
        if key in COUNTS and (type(value) is not int or not 0 <= value < 2**31):
            return False
        if key == "total_rating" and (type(value) not in (int, float) or not 0 <= value <= 100):
            return False
        if key == "first_release_date" and (type(value) is not int or abs(value) >= 2**62):
            return False
        if key in ("platforms", "themes") and (not isinstance(value, list) or not all(map(positive, value))):
            return False
    platforms = [{"id": i} for i in data["platforms"]]
    if basis != "igdb" and igdb_game_class(data) != "game":
        return False
    if basis == "announcement":
        if platforms or not data.get("summary"):
            return False
    elif not platforms:
        return False
    if basis in ("steam", "microsoft", "itch") and not set(data["platforms"]) <= {3, 6, 14}:
        return False
    if mobile_only({"platforms": platforms}) or erotic_game(data):
        return False
    image = body["image"]
    if image is not None and (not isinstance(image, str) or not re.fullmatch("[a-zA-Z0-9]{1,40}", image)):
        return False
    kind = igdb_game_class(data)
    if kind == "game":
        return bool(image) and "parent_game" not in data and "parent_slug" not in body
    parent = data.get("parent_game")
    return (positive(parent) and str(parent) != native
            and playable_child({"game_class": kind, "platforms": platforms}, data["name"]))


def pending(db, endpoint, native):
    return any(db.execute(f"SELECT 1 FROM {table} WHERE endpoint=? AND native=?",
                          (endpoint, native)).fetchone() for table in ("work", "source_change"))


def admission_cover(inbox, gid, cover):
    if not positive(cover) or pending(inbox, "covers", cover):
        return None
    row = inbox.execute("""SELECT data,revision,checksum FROM observation
        WHERE endpoint='covers' AND native=? AND NOT blocked""", (cover,)).fetchone()
    if not row:
        return None
    pic = json.loads(row[0])
    if not positive(pic.get("game")) or pic["game"] != gid:
        return None
    for reason, revision, evidence in inbox.execute("""SELECT reason,revision,evidence FROM unresolved
            WHERE endpoint='covers' AND native=?""", (cover,)):
        # Old workers held checksum-only updates. Require a single exact
        # replay of this revision. Do not clear the shared review history.
        if reason != "ambiguous_order" or revision != row[1] or not row[2]:
            return None
        events = json.loads(evidence)
        if not isinstance(events, list) or len(events) != 1 or not isinstance(events[0], list) or len(events[0]) != 2:
            return None
        op, update = events[0]
        if op != 2 or not isinstance(update, dict) or not update.get("checksum"):
            return None
        patch = {k: v for k, v in update.items() if k not in ("checksum", "updated_at")}
        if json.dumps(patch, sort_keys=True) != json.dumps(pic, sort_keys=True):
            return None
    return pic.get("image_id")


def newly_platformed(games, inbox, gid, data, stamp, reasons):
    """Only reopen an undated, platformless root after a complete newer observation."""
    if (reasons - {"verify_cover", "omitted_fields"} or igdb_game_class(data) != "game"
            or not data.get("platforms") or not positive(data.get("cover")) or not positive(stamp)):
        return False
    old = json.loads(games.execute("SELECT facts FROM games WHERE id=?", (gid,)).fetchone()[0])
    if (old.get("id") != gid or igdb_game_class(old) != "game" or erotic_game(old)
            or not positive(old.get("updated_at")) or stamp <= old["updated_at"]
            or old.get("platforms") or old.get("release_dates")
            or any(old.get(k) != data.get(k) for k in ("name", "slug"))
            or any(row.get(k) for row in (old, data)
                   for k in ("ports", "parent_game", "version_parent", "version_title", "versions"))):
        return False
    current = {key for key, in inbox.execute("""SELECT field FROM field_time
        WHERE endpoint='games' AND native=? AND stamp=?""", (gid, stamp))}
    return {"name", "slug", "game_type", "platforms", "themes", "cover"} <= current


def verified_child(inbox, endpoint, ref, gid):
    if (not positive(ref) or pending(inbox, endpoint, ref)
            or inbox.execute("SELECT 1 FROM unresolved WHERE endpoint=? AND native=?", (endpoint, ref)).fetchone()):
        return None
    row = inbox.execute("""SELECT data FROM observation WHERE endpoint=? AND native=?
        AND NOT blocked AND checksum<>''""", (endpoint, ref)).fetchone()
    item = json.loads(row[0]) if row else {}
    return item if item.get("game") == gid else None


def announcement(inbox, gid, data, stamp, reasons):
    # A new, independently corroborated root, never a back-catalogue stub.
    if ("new_game_hold" not in reasons or reasons - {"new_game_hold", "verify_cover", "unknown_eligibility"}
            or data.get("game_status") not in (None, 2, 3) or data.get("platforms") or data.get("ports")
            or data.get("parent_game") or data.get("version_parent") or not data.get("summary")
            or not data.get("involved_companies") or not data.get("websites")
            or data.get("rating_count") or data.get("first_release_date", stamp) < stamp):
        return False
    current = {k for k, in inbox.execute("""SELECT field FROM field_time WHERE endpoint='games'
        AND native=? AND stamp=?""", (gid, stamp))}
    if not {"game_type", "slug", "name", "summary", "cover", "themes", "involved_companies", "websites"} <= current:
        return False
    for ref in data.get("external_games", []):
        item = verified_child(inbox, "external_games", ref, gid)
        if not item or item.get("external_game_source") in (13, 15):
            return False
    for ref in data["involved_companies"]:
        item = verified_child(inbox, "involved_companies", ref, gid)
        if item and item.get("developer") is True and positive(item.get("company")):
            return True
    return False


def store_candidate(games, inbox, gid, proof, review):
    """Match the exact retained reference, rolling back to pending on conflicting observations."""
    row = games.execute("SELECT facts FROM games WHERE id=?", (gid,)).fetchone()
    if not row or pending(inbox, "games", gid):
        return None
    raw = json.loads(row[0])
    if (raw.get("id") != gid or igdb_game_class(raw) != "game" or erotic_game(raw)
            or any(raw.get(k) for k in ("platforms", "ports", "parent_game", "version_parent", "version_title"))
            or not raw.get("cover") or not proof.get("platforms")
            or not 0 <= time.time() - proof["checked"] < TTL):
        return None
    ref = reference(raw)
    if not ref or proof["ref"] != ref:
        return None
    for endpoint, key in (("games", gid), ("external_games", ref["native"]), ("covers", raw["cover"]["id"])):
        if (pending(inbox, endpoint, key) or any(inbox.execute(
                f"SELECT 1 FROM {table} WHERE endpoint=? AND native=?", (endpoint, key)).fetchone()
                for table in ("unresolved", "observation"))):
            return None
    fields = {k: v for k, v in raw.items() if k in FIELDS}
    fields.update(game_type=0, platforms=proof["platforms"])
    body = dict(op="admit", basis=ref["source"], revision=raw["updated_at"], observed=raw["updated_at"],
                fields=fields, image=raw["cover"].get("image_id"))
    if "themes" not in fields:
        if (not review or review.get("capture") != raw["checksum"] or review.get("cover") != body["image"]
                or review.get("updated") != raw["updated_at"] or review.get("slug") != raw.get("slug")
                or review.get("ref") != ref["native"] or review.get("clear") is not True):
            return None
        body["content_review"] = review["checked"]
    return body if valid(str(gid), body) else None


def direct_store(inbox, gid, data):
    refs = []
    for key in data.get("external_games", []):
        item = verified_child(inbox, "external_games", key, gid)
        if not item:
            return None
        if item.get("external_game_source") in (1, 11):
            refs.append(dict(item, id=key, external_game_source={"id": item["external_game_source"]}))
    if not refs:
        return None
    checksum = inbox.execute("SELECT checksum FROM observation WHERE endpoint='games' AND native=?", (gid,)).fetchone()
    return reference(dict(data, checksum=checksum[0], external_games=refs))


def mobile_restrictions(inbox, emit, out):
    # Only an explicit, current, mobile-only list may hide a provisional root.
    out.execute("CREATE TABLE provisional(native INTEGER PRIMARY KEY)")
    if any(name == "prior" for _, name, _ in out.execute("PRAGMA database_list")) and out.execute(
            "SELECT 1 FROM prior.sqlite_master WHERE type='table' AND name='provisional'").fetchone():
        out.execute("INSERT INTO provisional SELECT native FROM prior.provisional")
    out.execute("""INSERT OR IGNORE INTO provisional SELECT CAST(substr(key,11) AS INTEGER) FROM records
        WHERE json_extract(body,'$.basis') IS NOT NULL""")
    for gid, in out.execute("SELECT native FROM provisional"):
        row = inbox.execute("""SELECT data,stamp FROM observation JOIN field_time USING(endpoint,native,stamp)
            WHERE endpoint='games' AND native=? AND field='platforms' AND scope='excluded'
            AND NOT blocked AND checksum<>''""", (gid,)).fetchone()
        if not row:
            continue
        raw, stamp = row
        data = json.loads(raw)
        body = {"op": "mobile_only", "fields": {"platforms": data.get("platforms")}, "observed": stamp}
        if (igdb_game_class(data) == "game" and not data.get("ports") and not data.get("version_parent")
                and valid(str(gid), body) and not pending(inbox, "games", gid)
                and not inbox.execute("""SELECT 1 FROM unresolved WHERE endpoint='games' AND native=?
                    AND reason NOT IN ('new_game_hold','verify_cover','omitted_fields')""", (gid,)).fetchone()):
            emit("igdb.game:" + str(gid), body)


def candidates(games, inbox, emit, proofs=None, reviews=None, requests=None):
    for native, proof in (proofs or {}).items():
        body = store_candidate(games, inbox, int(native), proof, (reviews or {}).get(native))
        if body:
            emit("igdb.game:" + native, body)
    # Revisit shared observations independently on every deployment.
    baseline = {gid for gid, in games.execute("SELECT id FROM games")}
    for gid, raw, scope, revision, stamp in inbox.execute("""SELECT native,data,scope,revision,stamp
            FROM observation WHERE endpoint='games' AND NOT blocked AND checksum IS NOT NULL
            AND checksum<>'' AND scope<>'excluded' ORDER BY native"""):
        if pending(inbox, "games", gid):
            continue
        data = json.loads(raw)
        if data.get("version_parent"):
            continue
        reasons = {reason for reason, in inbox.execute(
            "SELECT reason FROM unresolved WHERE endpoint='games' AND native=?", (gid,))}
        if reasons - ALLOW or (gid in baseline and not newly_platformed(games, inbox, gid, data, stamp, reasons)):
            continue
        announced = igdb_game_class(data) == "game" and scope != "eligible"
        if announced and (gid in baseline or scope != "unknown" or not announcement(inbox, gid, data, stamp, reasons)):
            continue
        parent = data.get("parent_game")
        if parent:
            row = inbox.execute("SELECT blocked,scope,data FROM observation WHERE endpoint='games' AND native=?",
                                (parent,)).fetchone()
            row_parent = row
            if pending(inbox, "games", parent) or (row and (row[0] or row[1] != "eligible"
                                                           or igdb_game_class(json.loads(row[2])) != "game")):
                continue
        image = admission_cover(inbox, gid, data.get("cover"))
        fields = {k: v for k, v in data.items() if k in FIELDS}
        if gid in baseline and "omitted_fields" in reasons:
            current = {k for k, in inbox.execute("""SELECT field FROM field_time WHERE endpoint='games'
                AND native=? AND stamp=?""", (gid, stamp))}
            fields = {k: v for k, v in fields.items() if k in current}
        body = dict(op="admit", revision=revision, observed=stamp, fields=fields, image=image)
        if announced:
            fields["platforms"] = []
            body["basis"] = "announcement"
            ref = direct_store(inbox, gid, data)
            if ref and requests is not None:
                requests[str(gid)] = ref
                proof = (proofs or {}).get(str(gid), {})
                if (proof.get("ref") == ref and proof.get("platforms")
                        and 0 <= time.time() - proof["checked"] < TTL):
                    body["basis"] = ref["source"]
                    fields["platforms"] = proof["platforms"]
        if parent and row_parent:
            slug = json.loads(row_parent[2]).get("slug")
            if isinstance(slug, str) and re.fullmatch(r"[a-z0-9-]{1,500}", slug):
                body["parent_slug"] = slug
        if valid(str(gid), body):
            emit(f"igdb.game:{gid}", body)
