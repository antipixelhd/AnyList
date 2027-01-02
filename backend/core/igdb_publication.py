"""Publish gallery and store evidence from the local IGDB capture plus ordered receipts."""

import json
import os
import re
import sqlite3
from collections import defaultdict
from contextlib import closing
from pathlib import Path

from core.igdb_assets import game_artwork, steam_app
from core.game_types import INDEPENDENT, mobile_only

ART = ("artworks", "screenshots")
STEAM = "external_games"
IMAGE = re.compile(r"[A-Za-z0-9]{1,40}")
APP = re.compile(r"[1-9][0-9]{0,19}")


INDEX = Path(os.environ.get('MIRROR_INDEX', '/run/anylist/igdb-links.sqlite3'))


def local_links(natives):
    """Public version parents and non-standalone IDs, keyed by IGDB ID."""
    if not INDEX.is_file():
        return {}
    found = {}
    try:
        with closing(sqlite3.connect(INDEX.as_uri() + '?mode=ro&immutable=1', uri=True)) as db:
            for start in range(0, len(natives), 500):
                batch = natives[start:start + 500]
                marks = ','.join('?' for _ in batch)
                for native, name, parent in db.execute(f'SELECT id,name,parent FROM links WHERE id IN ({marks})', batch):
                    found[str(native)] = (name, str(parent) if parent else None)
    except sqlite3.Error:
        return {}
    return found


def index_capture(state, capture, signature):
    """The capture is immutable. Index every owner, including excluded games and bundles."""
    state.executescript("""
        CREATE TABLE IF NOT EXISTS binding(ref INTEGER, game INTEGER, app TEXT);
        CREATE TABLE IF NOT EXISTS progress(name TEXT PRIMARY KEY, value TEXT);
    """)
    if state.execute(
        "SELECT 1 FROM progress WHERE name='capture' AND value=?", (signature,)
    ).fetchone():
        return
    with state:
        state.execute("DELETE FROM binding")
        state.execute("DELETE FROM progress")
        for gid, raw in capture.execute("SELECT id,facts FROM games"):
            for item in json.loads(raw).get(STEAM) or []:
                app = item.get("uid")
                if (item.get("external_game_source") or {}).get(
                    "name"
                ) == "Steam" and steam_app(item.get("url")) == str(app):
                    state.execute(
                        "INSERT INTO binding VALUES(?,?,?)", (item["id"], gid, app)
                    )
        state.execute("CREATE INDEX IF NOT EXISTS by_app ON binding(app)")
        state.execute("CREATE INDEX IF NOT EXISTS by_game ON binding(game)")
        state.execute("INSERT INTO progress VALUES('capture',?)", (signature,))


class Evidence:
    def __init__(self, state, inbox):
        self.state = state
        self.inbox = inbox
        self.changes = {}
        self.children = defaultdict(list)
        self.owners = defaultdict(set)
        self.pending = set()
        for table in ("work", "source_change", "unresolved"):
            self.pending.update(
                inbox.execute(
                    f"SELECT endpoint,native FROM {table} "
                    "WHERE endpoint IN ('artworks','screenshots','external_games')"
                )
            )
        for endpoint, key, blocked, data in inbox.execute(
            "SELECT endpoint,native,blocked,data FROM observation "
            "WHERE endpoint IN ('artworks','screenshots','external_games')"
        ):
            row = json.loads(data)
            self.changes[endpoint, key] = None if blocked else row
            gid = row.get("game")
            if not gid or blocked:
                continue
            self.children[gid, endpoint].append(key)
            if endpoint == STEAM and row.get("external_game_source") == 1:
                self.owners[str(row.get("uid"))].add(gid)

    def bindings(self, gid, game, raw):
        if game.get("version_parent") or raw.get("version_parent"):
            return set()
        refs = set(game.get(STEAM) or [])
        candidates = set()
        for ref, app in self.state.execute(
            "SELECT ref,app FROM binding WHERE game=?", (gid,)
        ):
            if (STEAM, ref) not in self.changes and (STEAM, ref) not in self.pending:
                candidates.add(app)
        for ref in self.children[gid, STEAM]:
            row = self.changes[STEAM, ref]
            if (
                ref in refs
                and row.get("external_game_source") == 1
                and (STEAM, ref) not in self.pending
            ):
                candidates.add(str(row.get("uid")))
        verified = set()
        for app in candidates:
            if not APP.fullmatch(app):
                continue
            owners = set(self.owners[app])
            for ref, owner in self.state.execute(
                "SELECT ref,game FROM binding WHERE app=?", (app,)
            ):
                if (STEAM, ref) not in self.changes or (STEAM, ref) in self.pending:
                    owners.add(owner)
            if owners == {gid}:
                verified.add(app)
        return verified

    def project(self, gid, raw):
        obs = self.inbox.execute(
            "SELECT blocked,scope,data FROM observation "
            "WHERE endpoint='games' AND native=?",
            (gid,),
        ).fetchone()
        if obs and (obs[0] or obs[1] == "excluded"):
            return {}, set()
        game = json.loads(obs[2]) if obs else {}
        # Only a complete capture can establish absence from omitted lists.
        complete = bool(raw) or all(k in game for k in ART)
        merged = {}
        for field in ART:
            base = {item["id"]: item for item in raw.get(field) or []}
            rows = []
            for key in dict.fromkeys(
                [*base, *game.get(field, []), *self.children[gid, field]]
            ):
                item = base.get(key, {})
                child = self.changes.get((field, key), {})
                if child is None or (field, key) in self.pending:
                    complete = False
                    child = {}
                if child and child.get("game") != gid:
                    complete = False
                    continue
                image = child.get("image_id") or item.get("image_id")
                if not isinstance(image, str) or not IMAGE.fullmatch(image):
                    complete = False
                    continue
                row = {
                    **item,
                    **child,
                    "url": f"https://images.igdb.com/igdb/image/upload/t_thumb/{image}.jpg",
                }
                if not all(row.get(k) for k in ("width", "height")):
                    complete = False
                rows.append(row)
            merged[field] = rows
        attrs = game_artwork(merged)
        attrs["igdb_artwork_state"] = (
            ("available" if attrs["artwork"] else "empty") if complete else "partial"
        )
        return attrs, self.bindings(gid, game, raw)


def publication(work, attrs, apps):
    """Never use partial evidence to clear previously usable fields or override curation."""
    from core.game_content import erotic_game

    old = work.attributes or {}
    fields = work.field_sources or {}
    protected = set(work.protected_fields or [])
    patch = {}
    for key, value in attrs.items():
        field = "attributes." + key
        if field in protected or fields.get(field) not in (None, "igdb"):
            continue
        if key in ("artwork", "scene_artwork"):
            value = list(dict.fromkeys([*value, *(old.get(key) or [])]))
            if len(value) > len(attrs[key]):
                patch["igdb_artwork_state"] = "partial"
        if key == "igdb_artwork_state" and key in patch:
            continue
        if old.get(key) != value:
            patch[key] = value
    if patch.get("igdb_artwork_state") == old.get("igdb_artwork_state"):
        patch.pop("igdb_artwork_state", None)
    if (
        old.get("game_class") not in INDEPENDENT - {"bundle", "port"}
        or mobile_only(old)
        or erotic_game(old)
        or "identities" in protected
        or "steam.app" in protected
    ):
        apps = set()
    return patch, apps
