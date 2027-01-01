"""Pure IGDB edition evidence shared by on-host publishers."""
import json

from core.game_release_dates import timestamp_day
from core.game_types import EDITION_FIELDS, igdb_game_class, mobile_only


def identifier(value):
    value = value.get('id') if isinstance(value, dict) else value
    return value if type(value) is int and value > 0 else None


def edition_links(capture, inbox, ids, *, children_only=False):
    """Use current child evidence even when discovery starts from an older base list."""
    games = {}

    def game(gid):
        if gid in games:
            return games[gid]
        obs = inbox.execute("SELECT blocked,scope,data FROM observation WHERE endpoint='games' AND native=?",
                            (gid,)).fetchone()
        if obs and (obs[0] or obs[1] == 'excluded'):
            games[gid] = {}
        else:
            row = capture.execute('SELECT facts FROM games WHERE id=?', (gid,)).fetchone()
            raw = json.loads(row[0]) if row else {}
            if obs:
                raw.update(json.loads(obs[2]))
            games[gid] = raw
        return games[gid]

    links = {}

    def record(child, parent, kind):
        evidence = {}
        for gid, field in ((child, 'edition_day'), (parent, 'original_day')):
            day = timestamp_day(game(gid).get('first_release_date'))
            if day:
                evidence[field] = day.isoformat()
        links[str(child), str(parent), kind] = evidence

    for gid in ids:
        raw = game(gid)
        if not raw or raw.get('version_parent'):
            continue
        kind = igdb_game_class(raw)
        parent = identifier(raw.get('parent_game'))
        if (kind in EDITION_FIELDS.values() and parent and parent != gid and not mobile_only(raw)
                and game(parent) and not game(parent).get('version_parent')):
            record(gid, parent, kind)
        if children_only:
            continue
        for field, expected in EDITION_FIELDS.items():
            for item in raw.get(field) or ():
                child = identifier(item)
                if not child or child == gid:
                    continue
                candidate = game(child)
                if (igdb_game_class(candidate) == expected and not candidate.get('version_parent')
                        and not mobile_only(candidate) and identifier(candidate.get('parent_game')) in (None, gid)):
                    record(child, gid, expected)
    return links
