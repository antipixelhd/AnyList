"""Build/refresh the daily TMDB public ID/title export index off the ASGI loop."""

import argparse
import json
import os
import sys
from datetime import date, datetime, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "backend"))
from core.tmdb_daily_export import (
    build_export_index,
    default_index_path,
    read_index_meta,
)


def _acquire_lock(lock_path: Path):
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    handle = lock_path.open("a+b")
    try:
        if os.name == "nt":
            import msvcrt

            handle.seek(0)
            msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
        else:
            import fcntl

            fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        handle.close()
        return None
    return handle


def _release_lock(handle) -> None:
    if handle is None:
        return
    try:
        if os.name == "nt":
            import msvcrt

            handle.seek(0)
            msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)
        else:
            import fcntl

            fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
    except OSError:
        pass
    finally:
        handle.close()


def run(args) -> dict:
    target = Path(args.output) if args.output else default_index_path()
    lock = _acquire_lock(target.with_suffix(".lock"))
    if lock is None:
        return {"skipped": True, "reason": "locked"}
    try:
        if args.refresh:
            meta = read_index_meta(target)
            today = datetime.now(timezone.utc).date().isoformat()
            if meta and meta.get("export_date", "") >= today:
                return {"skipped": True, "export_date": meta["export_date"]}
        export_day = date.fromisoformat(args.export_date) if args.export_date else None
        return build_export_index(
            target,
            movie_path=Path(args.movie_file) if args.movie_file else None,
            series_path=Path(args.series_file) if args.series_file else None,
            export_date=export_day,
        )
    finally:
        _release_lock(lock)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--refresh", action="store_true", help="Import only when today's TMDB export is not indexed yet")
    parser.add_argument("--output", help="Destination SQLite file path (defaults to DATA_DIR/tmdb_daily_export.sqlite3)")
    parser.add_argument("--movie-file", help="Optional local TMDB movie export .json/.json.gz file")
    parser.add_argument("--series-file", help="Optional local TMDB TV series export .json/.json.gz file")
    parser.add_argument("--export-date", help="Optional ISO date (YYYY-MM-DD) for local export files")
    parsed = parser.parse_args()
    if hasattr(os, "nice"):
        os.nice(15)
    print(json.dumps(run(parsed)))
