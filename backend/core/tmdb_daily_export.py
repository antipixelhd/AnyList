"""Daily TMDB public ID/title export gate to avoid unnecessary remote search misses.

Streams official public TMDB daily export files (no TMDB API key or rate-limit
usage) into a compact read-only SQLite FTS5 index, swapped atomically on disk.
Used strictly as a negative-lookup gate when local catalogue search returns no
eligible hits: if no un-ingested TMDB title matches the query, search returns a
verified local empty immediately without hitting TMDB. Fails open whenever the
index is missing, stale, unreadable, or the query uses non-Latin scripts.
"""

from __future__ import annotations

import asyncio
import gzip
import io
import json
import logging
import os
import re
import sqlite3
import sys
import time
import unicodedata
from contextlib import contextmanager
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen

EXPORT_BASE_URL = "https://files.tmdb.org/p/exports"
EXPORT_KINDS = {
    "movie": ("movie_ids", "original_title"),
    "series": ("tv_series_ids", "original_name"),
}
DEFAULT_MAX_AGE = timedelta(days=7)
CANDIDATE_CAP = 200
_LATIN_QUERY_RE = re.compile(r"^[\x00-\x7f\u00c0-\u024f]+$")
_TOKEN_RE = re.compile(r"[0-9a-z\u00c0-\u024f]+", re.IGNORECASE)
_NON_ALNUM_RE = re.compile(r"[^0-9a-z]+")
_SPACE_RE = re.compile(r"\s+")
_WORLD_PREMIERE_RE = re.compile(r"\bworld\s+premiere[^\w]*$", re.IGNORECASE)
_MAX_TMDB_ID = 2147483647
_POPULARITY_SAFETY_FACTOR = 0.5
_MIN_POPULARITY_FLOOR = 1.0

log = logging.getLogger(__name__)


def default_index_path() -> Path:
    explicit = os.environ.get("TMDB_DAILY_EXPORT_PATH")
    if explicit:
        return Path(explicit)
    data_dir = os.environ.get("DATA_DIR")
    if data_dir:
        return Path(data_dir) / "tmdb_daily_export.sqlite3"
    try:
        from core.config import settings

        if settings.tmdb_daily_export_path is not None:
            return settings.tmdb_daily_export_path
        return settings.data_dir / "tmdb_daily_export.sqlite3"
    except Exception:
        return Path(__file__).resolve().parents[1] / "data" / "tmdb_daily_export.sqlite3"


def normalize_export_title(value: str) -> str:
    decomposed = unicodedata.normalize("NFKD", (value or "").strip())
    stripped = "".join(ch for ch in decomposed if unicodedata.category(ch) != "Mn").casefold()
    compact = _NON_ALNUM_RE.sub(" ", stripped).strip()
    return compact or _SPACE_RE.sub(" ", stripped)


def _query_tokens(term: str) -> list[str]:
    return [tok.casefold() for tok in _TOKEN_RE.findall(term or "") if tok]


def _fts_prefix_query(tokens: list[str]) -> str | None:
    if not tokens:
        return None
    return " ".join(f'"{tok}"*' for tok in tokens[:12])


@contextmanager
def _open_export_stream(kind: str, *, local_path: Path | None = None, export_date: date | None = None):
    prefix, _ = EXPORT_KINDS[kind]
    if local_path is not None:
        resolved_date = export_date or datetime.now(timezone.utc).date()
        opener = gzip.open if str(local_path).endswith(".gz") else open
        with opener(local_path, "rt", encoding="utf-8", errors="replace") as handle:
            yield resolved_date, handle
        return

    today = export_date or datetime.now(timezone.utc).date()
    last_error: Exception | None = None
    for offset in range(4):
        day = today - timedelta(days=offset)
        url = f"{EXPORT_BASE_URL}/{prefix}_{day:%m_%d_%Y}.json.gz"
        request = Request(url, headers={"User-Agent": "AnyList TMDB export importer/1"})
        try:
            with urlopen(request, timeout=90) as response:
                with gzip.GzipFile(fileobj=response) as compressed:
                    with io.TextIOWrapper(compressed, encoding="utf-8", errors="replace") as handle:
                        yield day, handle
                return
        except HTTPError as err:
            last_error = err
            # TMDB's S3 bucket returns 403 Forbidden (not 404) before today's export exists.
            if err.code in (403, 404):
                continue
            raise
        except URLError as err:
            last_error = err
            raise
    raise RuntimeError(f"Could not download TMDB {kind} daily export (last error: {last_error})")


def _iter_export_rows(kind: str, handle):
    _, title_field = EXPORT_KINDS[kind]
    for line in handle:
        line = line.strip()
        if not line:
            continue
        try:
            row = json.loads(line)
        except json.JSONDecodeError:
            continue
        if not isinstance(row, dict):
            continue
        if row.get("adult") is True:
            continue
        if kind == "movie" and row.get("video") is True:
            continue
        tmdb_id = row.get("id")
        if not isinstance(tmdb_id, int) or isinstance(tmdb_id, bool) or not (0 < tmdb_id <= _MAX_TMDB_ID):
            continue
        raw_title = row.get(title_field)
        if not isinstance(raw_title, str) or not raw_title.strip():
            continue
        if _WORLD_PREMIERE_RE.search(raw_title):
            continue
        title_norm = normalize_export_title(raw_title)
        if not title_norm:
            continue
        try:
            popularity = float(row.get("popularity") or 0.0)
        except (TypeError, ValueError):
            popularity = 0.0
        if popularity < 0 or popularity != popularity:
            popularity = 0.0
        yield (kind, tmdb_id, title_norm, popularity)


def _atomic_replace(src: Path, dst: Path) -> None:
    for attempt in range(5):
        try:
            os.replace(src, dst)
            return
        except PermissionError:
            if attempt == 4:
                raise
            time.sleep(0.1 * (attempt + 1))


def build_export_index(
    target: Path | None = None,
    *,
    movie_path: Path | None = None,
    series_path: Path | None = None,
    export_date: date | None = None,
    observed_at: datetime | None = None,
) -> dict:
    """Download/read TMDB daily exports and atomically build the local SQLite index."""
    output = Path(target) if target is not None else default_index_path()
    output.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = output.with_name(f"{output.name}.tmp.{os.getpid()}")
    if tmp_path.exists():
        tmp_path.unlink()

    counts = {"movie": 0, "series": 0}
    resolved_dates: list[date] = []
    stamp = (observed_at or datetime.now(timezone.utc)).astimezone(timezone.utc)

    try:
        conn = sqlite3.connect(tmp_path)
        try:
            conn.execute("PRAGMA journal_mode = OFF")
            conn.execute("PRAGMA synchronous = OFF")
            conn.execute("PRAGMA temp_store = MEMORY")
            conn.execute("PRAGMA cache_size = -32768")
            conn.execute("CREATE TABLE meta (key TEXT PRIMARY KEY, value TEXT NOT NULL)")
            conn.execute(
                """
                CREATE TABLE titles (
                    kind TEXT NOT NULL,
                    tmdb_id INTEGER NOT NULL,
                    title_norm TEXT NOT NULL,
                    popularity REAL NOT NULL,
                    PRIMARY KEY (kind, tmdb_id)
                ) WITHOUT ROWID
                """
            )
            conn.execute(
                """
                CREATE VIRTUAL TABLE titles_fts USING fts5(
                    title_norm,
                    kind UNINDEXED,
                    tmdb_id UNINDEXED,
                    popularity UNINDEXED,
                    tokenize = 'unicode61 remove_diacritics 2'
                )
                """
            )

            sources = (("movie", movie_path), ("series", series_path))
            for kind, local_file in sources:
                batch: list[tuple[str, int, str, float]] = []
                with _open_export_stream(kind, local_path=local_file, export_date=export_date) as (day, handle):
                    resolved_dates.append(day)
                    for record in _iter_export_rows(kind, handle):
                        batch.append(record)
                        if len(batch) >= 10000:
                            conn.executemany(
                                "INSERT OR REPLACE INTO titles (kind, tmdb_id, title_norm, popularity) VALUES (?, ?, ?, ?)",
                                batch,
                            )
                            counts[kind] += len(batch)
                            batch.clear()
                    if batch:
                        conn.executemany(
                            "INSERT OR REPLACE INTO titles (kind, tmdb_id, title_norm, popularity) VALUES (?, ?, ?, ?)",
                            batch,
                        )
                        counts[kind] += len(batch)
                        batch.clear()
                if counts[kind] == 0:
                    raise ValueError(f"Empty TMDB {kind} daily export")

            conn.execute("CREATE INDEX ix_titles_kind_exact ON titles (kind, title_norm)")
            conn.execute(
                "INSERT INTO titles_fts (title_norm, kind, tmdb_id, popularity) "
                "SELECT title_norm, kind, tmdb_id, popularity FROM titles"
            )
            conn.execute("INSERT INTO titles_fts(titles_fts) VALUES('optimize')")

            effective_date = min(resolved_dates) if resolved_dates else stamp.date()
            conn.executemany(
                "INSERT INTO meta (key, value) VALUES (?, ?)",
                [
                    ("complete", "1"),
                    ("export_date", effective_date.isoformat()),
                    ("observed_at", stamp.isoformat()),
                    ("movie_count", str(counts["movie"])),
                    ("series_count", str(counts["series"])),
                ],
            )
            conn.commit()
        finally:
            conn.close()

        _atomic_replace(tmp_path, output)
    except Exception:
        if tmp_path.exists():
            try:
                tmp_path.unlink()
            except OSError:
                pass
        raise

    return {
        "path": str(output),
        "export_date": min(resolved_dates).isoformat() if resolved_dates else stamp.date().isoformat(),
        "observed_at": stamp.isoformat(),
        "movie_count": counts["movie"],
        "series_count": counts["series"],
    }


def read_index_meta(path: Path | None = None) -> dict[str, str] | None:
    index_path = Path(path) if path is not None else default_index_path()
    if not index_path.is_file():
        return None
    try:
        conn = sqlite3.connect(f"file:{index_path.as_posix()}?mode=ro", uri=True, timeout=1.0)
        try:
            conn.execute("PRAGMA query_only = ON")
            rows = dict(conn.execute("SELECT key, value FROM meta").fetchall())
            return rows if rows.get("complete") == "1" else None
        finally:
            conn.close()
    except sqlite3.Error:
        return None


def _is_fresh(meta: dict[str, str] | None, *, max_age: timedelta = DEFAULT_MAX_AGE) -> bool:
    if not meta or meta.get("complete") != "1":
        return False
    raw = meta.get("observed_at")
    if not raw:
        return False
    try:
        observed = datetime.fromisoformat(raw)
        if observed.tzinfo is None:
            observed = observed.replace(tzinfo=timezone.utc)
    except ValueError:
        return False
    return datetime.now(timezone.utc) - observed <= max_age


def _candidate_terms(term: str) -> list[str]:
    terms = [term]
    if len(term.strip()) >= 3:
        # The gate is also used by the standalone importer and maintenance
        # scripts, where the full application Settings object may be absent.
        # Fuzzy expansion is an optimization, so a missing app configuration
        # must not turn a cheap export lookup into a failed lookup.
        alternatives = _standalone_fuzzy_terms(term)
        for alt in alternatives:
            if alt not in terms:
                terms.append(alt)
    return terms


def _standalone_fuzzy_terms(term: str) -> list[str]:
    """Small typo expansion that does not import application Settings."""
    candidates: list[str] = []

    def add(value: str) -> None:
        value = value.strip()
        if value and value.casefold() != term.casefold() and value not in candidates:
            candidates.append(value)

    for match in re.finditer(r"(.)\1+", term, flags=re.IGNORECASE):
        add(f"{term[:match.start()]}{match.group(1)}{term[match.end():]}")
    for wrong, right in (("a", "i"), ("i", "a"), ("e", "a"), ("a", "e"),
                         ("o", "u"), ("u", "o"), ("e", "i"), ("i", "e")):
        for match in re.finditer(wrong, term, flags=re.IGNORECASE):
            add(f"{term[:match.start()]}{right}{term[match.end():]}")
    return candidates[:8]


def _lookup_export_candidates_sync(
    term: str,
    media_type: str,
    *,
    min_popularity: float = 0.0,
    index_path: Path | None = None,
    max_age: timedelta = DEFAULT_MAX_AGE,
    cap: int = CANDIDATE_CAP,
) -> tuple[set[int], bool] | None:
    """Return (candidate_tmdb_ids, capped) or None when the gate should fail open."""
    if media_type not in EXPORT_KINDS:
        return None
    cleaned = (term or "").strip()
    if len(cleaned) < 2:
        return None
    if not _LATIN_QUERY_RE.match(cleaned):
        return None
    tokens = _query_tokens(cleaned)
    if not tokens:
        return None

    path = Path(index_path) if index_path is not None else default_index_path()
    if not path.is_file():
        return None

    try:
        conn = sqlite3.connect(f"file:{path.as_posix()}?mode=ro", uri=True, timeout=1.0)
        try:
            conn.execute("PRAGMA query_only = ON")
            meta = dict(conn.execute("SELECT key, value FROM meta").fetchall())
            if not _is_fresh(meta, max_age=max_age):
                return None

            found: set[int] = set()
            capped = False

            # Exact matches bypass popularity/vote floors in curated search, so check
            # exact normalized titles with zero popularity floor first.
            terms_to_check = _candidate_terms(cleaned)
            for candidate_term in terms_to_check:
                norm = normalize_export_title(candidate_term)
                if not norm:
                    continue
                rows = conn.execute(
                    "SELECT tmdb_id FROM titles WHERE kind = ? AND title_norm = ? LIMIT ?",
                    (media_type, norm, cap + 1),
                ).fetchall()
                for (tmdb_id,) in rows:
                    found.add(int(tmdb_id))
                if len(found) >= cap:
                    return found, True

            # Non-exact matches only matter if they could clear the active floor.
            # When curated (min_popularity > 0), apply a conservative 0.5x margin
            # (clamped >= 1.0) to allow intraday popularity swings while skipping
            # the un-ingested sub-1.0 tail (votes >= 250 titles are already in Tier-1).
            pop_floor = (
                max(_MIN_POPULARITY_FLOOR, float(min_popularity) * _POPULARITY_SAFETY_FACTOR)
                if min_popularity > 0
                else 0.0
            )

            seen_fts: set[str] = set()
            for candidate_term in terms_to_check:
                fts_q = _fts_prefix_query(_query_tokens(candidate_term))
                if not fts_q or fts_q in seen_fts:
                    continue
                seen_fts.add(fts_q)
                if pop_floor > 0:
                    rows = conn.execute(
                        "SELECT tmdb_id FROM titles_fts "
                        "WHERE titles_fts MATCH ? AND kind = ? AND popularity >= ? LIMIT ?",
                        (fts_q, media_type, pop_floor, cap + 1),
                    ).fetchall()
                else:
                    rows = conn.execute(
                        "SELECT tmdb_id FROM titles_fts "
                        "WHERE titles_fts MATCH ? AND kind = ? LIMIT ?",
                        (fts_q, media_type, cap + 1),
                    ).fetchall()
                for (tmdb_id,) in rows:
                    found.add(int(tmdb_id))
                if len(found) >= cap:
                    capped = True
                    break

            return found, capped
        finally:
            conn.close()
    except sqlite3.Error:
        log.debug("TMDB daily export index lookup failed; failing open", exc_info=True)
        return None


async def has_uningested_candidates(
    db,
    term: str,
    media_type: str,
    *,
    min_popularity: float = 0.0,
    index_path: Path | None = None,
    max_age: timedelta = DEFAULT_MAX_AGE,
) -> bool | None:
    """Check whether any matching TMDB title is absent from local catalogue_identities.

    Returns:
      - False: daily export is fresh and proves zero un-ingested matching titles exist.
      - True:  at least one un-ingested candidate exists (or match cap reached); fall back to TMDB.
      - None:  gate unavailable/stale/non-Latin; caller should fail open to TMDB.
    """
    outcome = await asyncio.to_thread(
        _lookup_export_candidates_sync,
        term,
        media_type,
        min_popularity=min_popularity,
        index_path=index_path,
        max_age=max_age,
    )
    if outcome is None:
        return None
    candidate_ids, capped = outcome
    if capped:
        return True
    if not candidate_ids:
        return False

    from sqlalchemy import select
    from models.catalogue import CatalogueIdentity

    namespace = f"tmdb.{media_type}"
    existing = set(
        (
            await db.scalars(
                select(CatalogueIdentity.external_id).where(
                    CatalogueIdentity.namespace == namespace,
                    CatalogueIdentity.external_id.in_([str(i) for i in candidate_ids]),
                )
            )
        ).all()
    )
    return any(str(cid) not in existing for cid in candidate_ids)


async def _run_importer(script: Path, *args: str, timeout: float = 1800) -> bool:
    process = None
    try:
        process = await asyncio.create_subprocess_exec(sys.executable, str(script), *args)
        async with asyncio.timeout(timeout):
            return await process.wait() == 0
    except asyncio.CancelledError:
        raise
    except (OSError, TimeoutError):
        return False
    finally:
        if process and process.returncode is None:
            try:
                process.terminate()
            except ProcessLookupError:
                pass
            await process.wait()


async def scheduler():
    """Keep the TMDB daily export gate refreshed once per day off the event loop."""
    if os.environ.get("PREVIEW_SLOT") in ("development-1", "development-2"):
        return
    from core.config import settings

    scripts_dir = Path(__file__).resolve().parents[2] / "scripts"
    import_script = scripts_dir / "import_tmdb_daily_export.py"
    await asyncio.sleep(60)
    while True:
        if not settings.local_screen_search_enabled:
            await asyncio.sleep(3600)
            continue
        from core.headroom import headroom_gate
        if not headroom_gate.allows("fast_lane"):
            await asyncio.sleep(120)
            continue
        delay = 3600
        if not await _run_importer(import_script, "--refresh", timeout=1800):
            log.warning("TMDB daily export refresh failed; previous index retained")
        else:
            # TMDB publishes daily exports around 07:00-08:00 UTC.
            stamp = datetime.now(timezone.utc)
            next_run = stamp.replace(hour=8, minute=30, second=0, microsecond=0)
            if next_run <= stamp:
                next_run += timedelta(days=1)
            delay = (next_run - stamp).total_seconds()
        await asyncio.sleep(delay)
