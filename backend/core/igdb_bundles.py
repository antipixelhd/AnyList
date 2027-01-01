"""Pure bundle evidence, shared by standalone and application publishers."""
import re

from core.igdb_assets import steam_app
from core.game_types import igdb_game_class

VERSION = 1


def igdb_steam_identities(raw):
    return [{"namespace": "steam.app", "external_id": str(x["uid"])} for x in raw.get("external_games") or []
            if isinstance(x, dict) and (x.get("external_game_source") or {}).get("name") == "Steam"
            and steam_app(x.get("url")) == str(x.get("uid"))]


def bundle_evidence(raw, *, require_same_name=False):
    """Find one unambiguous Steam app exposed by an IGDB bundle relation.

    IGDB uses ``bundles`` for both edition records and games that are sold as
    part of a collection.  The member often has no ``external_games`` entry of
    its own, so only looking at the member loses a valid store link.  A single
    bundle and app is safe evidence because the relation and the Steam
    identity are both provider-owned.  Ambiguous bundles remain unresolved.
    """
    from core.game_content import erotic_game

    candidates = {}
    raw_id = raw.get('id')
    raw_name = raw.get('name')
    for bundle in raw.get('bundles') or []:
        if (not isinstance(bundle, dict) or igdb_game_class(bundle) != 'bundle'
                or type(bundle.get('id')) is not int or bundle['id'] <= 0
                or bundle['id'] == raw_id):
            continue
        if require_same_name and (not isinstance(bundle.get('name'), str)
                or not isinstance(raw_name, str)
                or bundle['name'].casefold() != raw_name.casefold()):
            continue
        for app in {row['external_id'] for row in igdb_steam_identities(bundle)}:
            if re.fullmatch(r'[1-9][0-9]{0,9}', app) and int(app) <= 4294967295:
                candidates[(str(bundle['id']), app)] = bundle
    if len(candidates) != 1:
        return None, None
    (native, app), bundle = next(iter(candidates.items()))
    return {'version': VERSION, 'steam_bundle_id': native, 'steam_app_id': app,
            'steam_bundle_erotic': erotic_game(bundle)}, bundle


LOCAL_BUNDLE_MEMBER_CLASSES = frozenset({'game', 'standalone_expansion', 'remake'})


def _load_local_game(capture, inbox, gid):
    import json
    raw = {}
    row = capture.execute('SELECT facts FROM games WHERE id=?', (gid,)).fetchone()
    if row and row[0]:
        raw = json.loads(row[0])
    if inbox is not None:
        obs = inbox.execute(
            "SELECT blocked, scope, data FROM observation WHERE endpoint='games' AND native=?",
            (gid,),
        ).fetchone()
        if obs:
            if obs[0] or obs[1] == 'excluded':
                return None
            if obs[2]:
                overlay = json.loads(obs[2])
                merged = {**raw, **overlay}
                # Webhook observations store unexpanded integer IDs for external_games;
                # keep expanded capture dicts when the overlay only has integer refs.
                if (isinstance(raw.get('external_games'), list)
                        and isinstance(overlay.get('external_games'), list)
                        and any(isinstance(x, int) for x in overlay['external_games'])):
                    merged['external_games'] = raw['external_games']
                raw = merged
    return raw or None


def local_bundle_evidence(capture, inbox, ids):
    """Resolve unambiguous Steam bundle sources for local IGDB mirror records."""

    bundle_cache = {}
    resolved = {}
    for raw_gid in ids:
        gid = int(raw_gid)
        game = _load_local_game(capture, inbox, gid)
        if not game or game.get('version_parent'):
            continue
        if igdb_game_class(game) not in LOCAL_BUNDLE_MEMBER_CLASSES:
            continue
        if igdb_steam_identities(game):
            continue
        raw_bundles = game.get('bundles') or []
        if not isinstance(raw_bundles, list) or not raw_bundles:
            continue
        hydrated = []
        for entry in raw_bundles:
            bid = entry.get('id') if isinstance(entry, dict) else entry
            if type(bid) is not int or bid <= 0 or bid == gid:
                continue
            if bid not in bundle_cache:
                bundle_cache[bid] = _load_local_game(capture, inbox, bid)
            bundle_doc = bundle_cache[bid]
            if isinstance(bundle_doc, dict):
                hydrated.append(bundle_doc)
        if not hydrated:
            continue
        sources, target = bundle_evidence({**game, 'bundles': hydrated})
        if sources and target:
            resolved[str(gid)] = (sources, target)
    return resolved
