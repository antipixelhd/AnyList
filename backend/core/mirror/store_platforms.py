"""Bounded public store evidence. Publisher validates the original IGDB reference again."""
import html
import json
import re
import time
import urllib.request
from pathlib import Path

from core.mirror.feed import atomic

STORES = {1: "steam", 11: "microsoft", 30: "itch"}
REQUESTS = Path("/var/lib/anylist-delivery/store-requests")
RESULTS = Path("/var/lib/anylist-store-platforms/verified.json")
TTL = 7 * 86400


def address(ref):
    uid, source = ref["uid"], ref["source"]
    if source == "steam" and re.fullmatch(r"[1-9][0-9]{0,9}", uid):
        return "https://store.steampowered.com/api/appdetails?l=english&cc=us&appids=" + uid
    if source == "microsoft" and re.fullmatch(r"[A-Z0-9]{12}", uid):
        return "https://apps.microsoft.com/detail/" + uid.lower() + "?hl=en-US&gl=US"
    if (source == "itch" and re.fullmatch(r"[1-9][0-9]{0,11}", uid)
            and re.fullmatch(r"https://[a-z0-9][a-z0-9-]{0,62}\.itch\.io/[a-z0-9-]{1,140}", ref.get("url", ""))):
        return ref["url"]
    raise ValueError("Invalid store reference")


def reference(raw):
    refs = []
    for item in raw.get("external_games") or []:
        source = STORES.get((item.get("external_game_source") or {}).get("id"))
        if source:
            ref = dict(source=source, uid=str(item.get("uid")), native=item["id"])
            if source == "itch":
                ref["url"] = item.get("url") or ""
            try:
                address(ref)
            except ValueError:
                continue
            refs.append(ref)
    if len(refs) == 1 and raw.get("checksum") and raw.get("name"):
        return dict(**refs[0], name=raw["name"], checksum=raw["checksum"])


def platforms(ref, page):
    """Match the storefront product itself. Do not use recommendations or search results."""
    uid = ref["uid"]
    if ref["source"] == "steam":
        record = json.loads(page)[uid]
        data = record.get("data") or {}
        if (record.get("success") is not True or data.get("type") != "game"
                or str(data.get("steam_appid")) != uid or data.get("name") != ref["name"]):
            return []
        return [v for k, v in (("windows", 6), ("mac", 14), ("linux", 3)) if data["platforms"].get(k) is True]
    title = re.search(r"<title[^>]*>([^<]+)</title>", page, re.I)
    title = html.unescape(title[1]).strip() if title else ""
    if ref["source"] == "microsoft":
        return [6] if (title == ref["name"] + " - Download and play on Windows | Microsoft Store"
                       and "/detail/" + uid.lower() in page.lower()) else []
    # The jam version is the original, never strip other edition qualifiers.
    if (not any(title.startswith(ref["name"] + suffix) for suffix in (" by ", " (Jam Version) by "))
            or 'data-game_id="' + uid + '"' not in page):
        return []
    row = re.search(r"<td>Platforms</td><td>(.*?)</td>", page, re.S)
    return [v for k, v in (("windows", 6), ("osx", 14), ("linux", 3))
            if row and 'href="https://itch.io/games/platform-' + k + '"' in row[1]]


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args):
        return None


def collect():
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), NoRedirect())
    now = int(time.time())
    previous = json.loads(RESULTS.read_text()) if RESULTS.exists() else {}
    requests = {}
    for path in REQUESTS.glob("*.json"):
        requests.update(json.loads(path.read_text()))
    saved = {k: v for k, v in previous.items() if requests.get(k) == v["ref"] and 0 <= now-v["checked"] < TTL}
    failures = 0
    due = sorted(requests, key=lambda k: saved.get(k, {}).get("attempt", 0))
    for key in due[:64]:
        ref = requests[key]
        try:
            with opener.open(address(ref), timeout=7) as response:
                page = response.read(1500001)
            if len(page) > 1500000:
                raise ValueError("Oversize page")
            ids = platforms(ref, page.decode("utf-8"))
            saved[key] = dict(ref=ref, checked=now, platforms=ids)
        except (OSError, KeyError, ValueError, TypeError):
            failures += 1
            saved.setdefault(key, dict(ref=ref, checked=now, platforms=[]))
        saved[key]["attempt"] = now
        time.sleep(0.6)
    atomic(RESULTS, saved)
    print("requested", len(requests), "verified", sum(bool(v["platforms"]) for v in saved.values()),
          "errors", failures)
    if due and failures == min(len(due), 64):
        raise SystemExit("No store responses")


if __name__ == "__main__":
    collect()
