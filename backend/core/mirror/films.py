"""Private TMDB movie projection. No application imports, credentials or identity mappings."""
import hashlib
import json
import re
import time
import zlib

MOVIE = {"id", "adult", "title", "original_title", "overview", "original_language",
         "poster_path", "runtime", "release_date", "vote_count", "vote_average", "popularity",
         "origin_country"}
PERSON = {"id", "name", "profile_path", "known_for_department", "credit_id", "order", "character",
          "department", "job", "popularity"}
COMPANY = {"id", "name", "logo_path", "origin_country"}
LIMIT = 4 * 1024 * 1024


def pick(row, fields):
    return {k: row[k] for k in fields if k in row}


def select_facts(raw):
    facts = pick(raw, MOVIE)
    facts["external_ids"] = pick(raw.get("external_ids") or {}, {"imdb_id"})
    facts["production_countries"] = [pick(row, {"iso_3166_1"}) for row in raw.get("production_countries") or []]
    facts["genres"] = [pick(row, {"id", "name"}) for row in raw.get("genres") or []]
    facts["production_companies"] = [pick(row, COMPANY) for row in raw["production_companies"]]
    facts["credits"] = {group: [pick(row, PERSON) for row in raw["credits"][group]] for group in ("cast", "crew")}
    return facts


def publish_films(source, out, emit):
    out.execute("CREATE TABLE films(native INTEGER PRIMARY KEY, payload BLOB NOT NULL)")
    now = int(time.time())
    for native, stored, digest, observed, expires in source.execute("""
            SELECT d.native,d.facts,d.digest,d.observed,d.expires FROM detail d NOT INDEXED
            JOIN verified_projection v USING(kind,native,observed,digest)
            WHERE d.kind='movie' AND d.expires>? ORDER BY d.native""", (now + 86400,)):
        if hashlib.sha256(stored.encode()).hexdigest() != digest or not 0 < observed <= now + 60:
            raise ValueError("Unverified movie source")
        raw = json.loads(stored)
        if raw.get("id") != native:
            raise ValueError("Wrong movie identity")
        # Only the collector's settled projection is eligible. A missing video
        # flag on this reduced projection is not a new remote admission decision.
        if (raw.get("adult") is not False or raw.get("video") or not raw.get("title")
                or not isinstance(raw.get("production_companies"), list)
                or not all(isinstance((raw.get("credits") or {}).get(g), list) for g in ("cast", "crew"))):
            continue
        data = json.dumps(select_facts(raw), sort_keys=True, ensure_ascii=False,
                          allow_nan=False, separators=(",", ":")).encode()
        if len(data) > LIMIT:
            raise ValueError("Movie exceeds delivery bound")
        out.execute("INSERT INTO films VALUES(?,?)", (native, zlib.compress(data, 3)))
        emit(f"tmdb.movie:{native}", {"op": "film", "digest": hashlib.sha256(data).hexdigest(),
              "source": digest, "observed": observed, "expires": expires})


def valid_header(body):
    return (set(body) == {"op", "digest", "source", "observed", "expires"} and body["op"] == "film"
            and all(isinstance(body[k], str) and re.fullmatch("[a-f0-9]{64}", body[k]) for k in ("digest", "source"))
            and type(body["expires"]) is int and type(body["observed"]) in (int, float)
            and 0 < body["observed"] <= time.time() + 60 and body["expires"] > time.time()
            and body["expires"] > body["observed"])


def read_film(feed, native, body):
    row = feed.execute("SELECT payload FROM films WHERE native=?", (int(native),)).fetchone()
    if not row or not valid_header(body):
        raise ValueError("Missing or expired film")
    decoder = zlib.decompressobj()
    data = decoder.decompress(row[0], LIMIT + 1)
    if (len(data) > LIMIT or not decoder.eof or decoder.unused_data
            or hashlib.sha256(data).hexdigest() != body["digest"]):
        raise ValueError("Invalid movie payload")
    raw = json.loads(data)
    if (raw != select_facts(raw) or type(raw.get("id")) is not int or str(raw["id"]) != native
            or raw.get("adult") is not False or not isinstance(raw.get("title"), str)
            or not 0 < len(raw["title"].strip()) <= 500 or b"\\u0000" in data):
        raise ValueError("Invalid movie projection")
    return raw
