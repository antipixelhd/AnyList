"""Provider asset projections shared with the standalone mirror publisher."""
import re
from urllib.parse import urlparse

GAME_ARTWORK_VERSION = 7


def image(value):
    if not value:
        return None
    if isinstance(value, dict):
        value = value.get("url")
    if not isinstance(value, str):
        return None
    if value.startswith("//"):
        value = "https:" + value
    # Untrusted metadata URLs must never become executable browser links.
    return value if urlparse(value).scheme == "https" else None


def steam_app(url):
    parsed = urlparse(url or "")
    if parsed.scheme != "https" or parsed.hostname != "store.steampowered.com":
        return None
    match = re.match(r"^/app/([1-9][0-9]*)(?:/|$)", parsed.path)
    return match.group(1) if match else None


def game_artwork(raw):
    gallery, scenes = [], []
    # IGDB still reports some standalone logos only in the legacy type field.
    # Screenshots have no promotional/gameplay classification in the API.
    priorities={2:0,3:1,1:2,4:3,16:4}
    for field in ('artworks','screenshots'):
        for position,row in enumerate(raw.get(field) or []):
            if not isinstance(row,dict) or row.get('animated'):continue
            kind=row.get('image_type')
            if kind in (5,6,7,8,9,10,11,12,13,14,15):continue
            if kind is None and row.get('artwork_type') in (5,6,7,14):continue
            width,height=(row.get(key) for key in ('width','height'))
            if all(type(value) is int and value>0 for value in (width,height)) and max(width,height)<256:continue
            url=image(row)
            if not url:continue
            priority=priorities.get(kind,2) if field=='artworks' else 5
            gallery.append((priority,position,url))
            # Wide key art and Steam-shaped banners are valid hero candidates.
            if all(type(value) is int and value>0 for value in (width,height)) and width>=640 and 1.25<=width/height<=4:
                scenes.append((priority,-width*height,position,url))
    ordered=list(dict.fromkeys(row[-1] for row in sorted(scenes)))
    return {'artwork':list(dict.fromkeys(row[-1] for row in sorted(gallery))),
            'scene_artwork':ordered,'artwork_policy_version':GAME_ARTWORK_VERSION}
