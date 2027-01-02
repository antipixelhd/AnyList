"""Closed schemas. A feed cannot choose arbitrary columns, URLs or local keys."""
import json
import re
import time
from datetime import date

from core.mirror.admissions import valid
from core.mirror.films import valid_header
from core.game_types import EDITION_FIELDS
from core.igdb_assets import GAME_ARTWORK_VERSION

STREAMS = {"films": "tmdb.films", "bundles": "igdb.bundles", "admissions": "igdb.admissions", "editions": "igdb.editions", "gallery": "igdb.media", "steam": "igdb.media",
           "tmdb": "tmdb.titles", "tvdb": "tvdb.titles"}


def decode(scope, key, encoded):
    match = re.fullmatch(
        r"(igdb|tmdb|tvdb)\.(game|movie|series):([1-9][0-9]{0,17})", key)
    if not match:
        raise ValueError("Invalid mirror key")
    provider, kind, native = match.groups()
    if (provider != scope.split(".")[0] or (provider == "igdb") != (kind == "game")
            or len(encoded) > 65536):
        raise ValueError("Invalid mirror identity")
    body = json.loads(encoded)
    if body == {"op": "suspend"}:
        return kind, native, body
    if scope == "igdb.media" and body.get("op") == "steam_only":
        app = body.get("steam")
        if (set(body) != {"op", "steam"} or not isinstance(app, str)
                or not re.fullmatch("[1-9][0-9]{0,9}", app) or int(app) > 4294967295):
            raise ValueError("Invalid direct Steam reference")
        return kind, native, body
    if scope == "tmdb.films":
        if kind != "movie" or not valid_header(body):
            raise ValueError("Invalid film reference")
        return kind, native, body
    if scope == "igdb.bundles":
        if (set(body) != {"op", "version", "steam_bundle_id", "steam_app_id", "steam_bundle_erotic"}
                or body["op"] != "project" or body["version"] != 1
                or not re.fullmatch("[1-9][0-9]{0,17}", body["steam_bundle_id"])
                or body["steam_bundle_id"] == native or type(body["steam_bundle_erotic"]) is not bool
                or not re.fullmatch("[1-9][0-9]{0,9}", body["steam_app_id"])
                or int(body["steam_app_id"]) > 4294967295):
            raise ValueError("Invalid bundle evidence")
        return kind, native, body
    if scope == "igdb.admissions":
        if not valid(native, body):
            raise ValueError("Invalid game admission")
        return kind, native, body
    if scope == "igdb.editions":
        if (set(body) - {"parent_policy"} != {"op", "parent", "edition", "dates"} or body["op"] != "project"
                or not re.fullmatch("[1-9][0-9]{0,17}", body["parent"]) or body["parent"] == native
                or body.get("parent_policy", "unverified") not in {"eligible", "excluded", "dependency", "unverified", "awaiting_platform"}
                or body["edition"] not in EDITION_FIELDS.values() or not isinstance(body["dates"], dict)
                or set(body["dates"]) - {"original_day", "edition_day"}
                or any(date.fromisoformat(v).isoformat() != v for v in body["dates"].values())):
            raise ValueError("Invalid edition reference")
        return kind, native, body
    fields = body["fields"]
    if body["op"] != "project" or not isinstance(fields, dict) or not fields:
        raise ValueError("Invalid projection")
    if provider == "igdb":
        if (set(body) - {"version_parent"} != {"op", "fields", "steam"} or
                ("version_parent" in body and (not re.fullmatch("[1-9][0-9]{0,17}", body["version_parent"])
                                               or body["version_parent"] == native or body["steam"] is not None)) or
                set(fields) != {"artwork", "scene_artwork", "artwork_policy_version", "igdb_artwork_state"}
                or fields["artwork_policy_version"] != GAME_ARTWORK_VERSION
                or fields["igdb_artwork_state"] not in ("available", "empty", "partial")
                or (body["steam"] is not None and not re.fullmatch("[1-9][0-9]{0,19}", body["steam"]))):
            raise ValueError("Unsupported game projection")
        for field in ("artwork", "scene_artwork"):
            if not isinstance(fields[field], list) or not all(
                    re.fullmatch("[A-Za-z0-9]{1,40}", image) for image in fields[field]):
                raise ValueError("Invalid artwork reference")
    else:
        if (set(body) != {"op", "fields", "observed", "expires"}
                or set(fields) - {"name", "description"}
                or len(fields.get("name", "")) > 500
                or any(not isinstance(v, str) or not 0 < len(v) <= 8192 or "\0" in v for v in fields.values())):
            raise ValueError("Invalid title projection")
        if provider == "tmdb" and (type(body["expires"]) is not int or body["expires"] <= time.time()):
            raise ValueError("Expired title evidence")
    return kind, native, body
