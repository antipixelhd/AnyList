"""One-off recovery of surviving IGDB changes. No timer, deletes, or catalogue writes."""
import asyncio
import json
import sqlite3
from contextlib import closing
from pathlib import Path

START, END = 1798578795, 1798814354
ROOT = Path("/var/lib/anylist-gap-324195")
# Only endpoints with source update clocks. Fetch unclocked dependencies
# through the changed games' explicit references, never by guessing a time.
FIELDS = {
    "external_games": "game,uid,external_game_source",
    "release_dates": "game,date,y,m,platform",
    "involved_companies": "game,company,developer,publisher,porting,supporting",
    "collections": "name,games", "companies": "name", "franchises": "name,games",
    "game_localizations": "game,name",
    "platforms": "name,platform_family",
    "genres": "name", "themes": "name", "characters": "name,games",
}
LINKS = {"covers": "game,image_id", "artworks": "game,image_id", "screenshots": "game,image_id",
         "alternative_names": "game,name", "websites": "game", "age_ratings": "organization,rating_category"}


def save(db, endpoint, rows, after, targets=None):
    seen = set()
    for row in rows:
        n = row["id"]
        if (type(n) is not int or n <= after or n in seen or not isinstance(row.get("checksum"), str)
                or not row["checksum"]):
            raise ValueError("Invalid source page")
        if targets is None:
            if type(row.get("updated_at")) is not int or not START <= row["updated_at"] <= END:
                raise ValueError("Outside recovery interval")
            after = n
        elif n not in targets or (endpoint != "age_ratings" and row.get("game") not in targets[n]):
            raise ValueError("Unexpected dependency")
        seen.add(n)
        db.execute("INSERT INTO facts VALUES(?,?,?)", (endpoint, n, json.dumps(row, allow_nan=False)))
    return after


async def scan(db, request, endpoint, fields):
    cursor = db.execute("SELECT coalesce(max(native),0) FROM facts WHERE endpoint=?", (endpoint,)).fetchone()[0]
    for _ in range(160):
        page = await request(endpoint, f"fields id,checksum,updated_at,{fields}; where updated_at >= {START} "
                            f"& updated_at <= {END} & id > {cursor}; sort id asc; limit 250;")
        with db:
            cursor = save(db, endpoint, page, cursor)
            if not page:
                db.execute("INSERT INTO done VALUES(?)", (endpoint,))
                return
    raise ValueError("Recovery page budget reached")


async def dependencies(db, request, endpoint, fields):
    refs = {}
    for n, game in db.execute("SELECT native,game FROM needed WHERE endpoint=?", (endpoint,)):
        refs.setdefault(n, set()).add(game)
    todo = sorted(refs.keys() - {n for n, in db.execute("SELECT native FROM checked WHERE endpoint=?", (endpoint,))})
    for start in range(0, len(todo), 200):
        batch = todo[start:start + 200]
        page = await request(endpoint, f"fields id,checksum,{fields}; where id=({','.join(map(str,batch))}); limit 200;")
        with db:
            save(db, endpoint, page, 0, {k: refs[k] for k in batch})
            db.executemany("INSERT INTO checked VALUES(?,?)", [(endpoint,k) for k in batch])
    with db:
        db.execute("INSERT INTO done VALUES(?)", (endpoint,))


async def recover(db):
    import staging
    from core.catalogue_providers import ProviderError, ProviderHTTP, settings
    from db import AsyncSessionLocal

    db.executescript("""
        CREATE TABLE IF NOT EXISTS facts(endpoint TEXT,native INTEGER,body TEXT,PRIMARY KEY(endpoint,native));
        CREATE TABLE IF NOT EXISTS checked(endpoint TEXT,native INTEGER,PRIMARY KEY(endpoint,native));
        CREATE TABLE IF NOT EXISTS done(endpoint TEXT PRIMARY KEY);
    """)
    http = ProviderHTTP(session_factory=AsyncSessionLocal)
    auth = await http.request("igdb","POST","https://id.twitch.tv/oauth2/token",cache=False,attempts=1,
        data={"client_id":settings.igdb_client_id,"client_secret":settings.igdb_client_secret,"grant_type":"client_credentials"})
    calls = 0

    async def request(endpoint, query):
        nonlocal calls
        calls += 1
        if calls > 500:
            raise RuntimeError("Request budget reached")
        await asyncio.sleep(1.1)
        result = await http.request("igdb","POST","https://api.igdb.com/v4/"+endpoint,cache=False,attempts=2,
            headers={"Client-ID":settings.igdb_client_id,"Authorization":"Bearer "+auth["access_token"]},content=query)
        if not isinstance(result,list) or len(result)>250:
            raise ValueError("Invalid page")
        return result

    # These reference tables have no reliable update clock. Keep only a
    # present-day checksum inventory, never enqueue it as a historical event.
    for endpoint in ("platform_families", "game_types", "game_statuses", "external_game_sources", "date_formats"):
        db.execute("CREATE TABLE IF NOT EXISTS reference(endpoint TEXT,native INTEGER,checksum TEXT,PRIMARY KEY(endpoint,native))")
        if db.execute("SELECT 1 FROM reference WHERE endpoint=?", (endpoint,)).fetchone():
            continue
        rows = await request(endpoint, "fields id,checksum; sort id asc; limit 250;")
        if not rows or len(rows) == 250 or any(type(r.get("id")) is not int or not r.get("checksum") for r in rows):
            raise ValueError("Incomplete reference inventory")
        with db:
            db.executemany("INSERT INTO reference VALUES(?,?,?)", [(endpoint,r["id"],r["checksum"]) for r in rows])
        print(endpoint,len(rows),"reference",flush=True)
    fields = {"games": ",".join(sorted(staging.GAME)), **FIELDS}
    if db.execute("SELECT 1 FROM sqlite_master WHERE name='needed'").fetchone():
        fields.update(LINKS)
    for endpoint, projection in fields.items():
        if db.execute("SELECT 1 FROM done WHERE endpoint=?", (endpoint,)).fetchone():
            continue
        if endpoint in LINKS and not db.execute("SELECT 1 FROM done WHERE endpoint='games'").fetchone():
            break
        try:
            await (dependencies if endpoint in LINKS else scan)(db,request,endpoint,projection)
        except ProviderError as exc:
            print(endpoint, exc.code, flush=True)
            if exc.code != "bad_response":
                raise
            continue
        print(endpoint,db.execute("SELECT count(*) FROM facts WHERE endpoint=?", (endpoint,)).fetchone()[0],calls,flush=True)
    if db.execute("SELECT count(*) FROM done").fetchone()[0]!=len(fields):
        raise ValueError("Incomplete inventory")


async def main():
    from core.game_work import Priority, work_context
    from db import engine
    try:
        with closing(sqlite3.connect(ROOT / "inventory.db",timeout=30)) as db, work_context(Priority.RETRY,"mirror-maintenance"):
            await recover(db)
    finally:
        await engine.dispose()


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except Exception as exc:  # noqa: BLE001 - never emit source payloads or credentials
        raise SystemExit(f"{type(exc).__name__} {getattr(exc, 'code', '')}") from None
