"""Native IGDB admissions from the verified overlay. No API or app database access."""
import json
import re
import time

from core.game_content import erotic_game
from core.game_types import INDEPENDENT, igdb_game_class, mobile_only, playable_child

TEXT = {"name": 500, "slug": 500, "summary": 32768}
COUNTS = {"rating_count", "hypes"}
FIELDS = set(TEXT) | COUNTS | {"game_type", "platforms", "themes", "parent_game",
                              "first_release_date", "total_rating"}
ALLOW = {"new_game_hold", "verify_cover", "verify_membership", "omitted_fields", "unknown_eligibility"}


def positive(value):
    return type(value) is int and 0 < value < 10**18


def parent_policy(games, inbox, native):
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
        return "unverified"
    return "eligible"


def valid(native, body):
    if (set(body) - {"parent_slug"} != {"op", "revision", "observed", "fields", "image"} or body["op"] != "admit"
            or not positive(body["revision"]) or not positive(body["observed"])
            or body["observed"] > time.time() + 60):
        return False
    if "parent_slug" in body and (not isinstance(body["parent_slug"], str)
                                  or not re.fullmatch(r"[a-z0-9-]{1,500}", body["parent_slug"])):
        return False
    data = body["fields"]
    if (not isinstance(data, dict) or set(data) - FIELDS
            or not {"game_type", "name", "slug", "platforms", "themes"} <= data.keys()):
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
    if not platforms or mobile_only({"platforms": platforms}) or erotic_game(data):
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


def candidates(games, inbox, emit):
    # All eligible observations outside the original capture, including those
    # already admitted on a different deployment. Never consume a global queue.
    baseline = {gid for gid, in games.execute("SELECT id FROM games")}
    for gid, raw, scope, revision, stamp in inbox.execute("""SELECT native,data,scope,revision,stamp
            FROM observation WHERE endpoint='games' AND NOT blocked AND checksum IS NOT NULL
            AND checksum<>'' AND scope<>'excluded' ORDER BY native"""):
        if gid in baseline or pending(inbox, "games", gid):
            continue
        data = json.loads(raw)
        if data.get("version_parent") or (igdb_game_class(data) == "game" and scope != "eligible"):
            continue
        if any(reason not in ALLOW for reason, in inbox.execute(
                "SELECT reason FROM unresolved WHERE endpoint='games' AND native=?", (gid,))):
            continue
        parent = data.get("parent_game")
        if parent:
            row = inbox.execute("SELECT blocked,scope,data FROM observation WHERE endpoint='games' AND native=?",
                                (parent,)).fetchone()
            row_parent = row
            if pending(inbox, "games", parent) or (row and (row[0] or row[1] != "eligible"
                                                           or igdb_game_class(json.loads(row[2])) != "game")):
                continue
        image = None
        cover = data.get("cover")
        if cover and not pending(inbox, "covers", cover):
            row = inbox.execute("""SELECT data FROM observation WHERE endpoint='covers' AND native=?
                AND NOT blocked AND NOT EXISTS (SELECT 1 FROM unresolved WHERE endpoint='covers' AND native=?)""",
                (cover, cover)).fetchone()
            if row:
                pic = json.loads(row[0])
                if pic.get("game") == gid:
                    image = pic.get("image_id")
        fields = {k: v for k, v in data.items() if k in FIELDS}
        body = dict(op="admit", revision=revision, observed=stamp, fields=fields, image=image)
        if parent and row_parent:
            slug = json.loads(row_parent[2]).get("slug")
            if isinstance(slug, str) and re.fullmatch(r"[a-z0-9-]{1,500}", slug):
                body["parent_slug"] = slug
        if valid(str(gid), body):
            emit(f"igdb.game:{gid}", body)
