"""Classify changed paths for GitHub Actions CI jobs.

Keeps the disposable PostgreSQL media-provider matrix scoped to provider,
sync, webhook, schema/migration, and dependency changes rather than running
it on unrelated backend edits.
"""
from __future__ import annotations

import sys

BACKEND_PREFIXES = (
    "backend/",
    "scripts/backend_ci.py",
    "scripts/backend_ci_timings.json",
    "scripts/ci_path_filter.py",
    ".github/workflows/ci.yml",
)

FRONTEND_PREFIXES = (
    "frontend/",
    ".github/workflows/ci.yml",
)

MEDIA_EXACT_OR_PREFIXES = (
    "scripts/run_media_provider_matrix.py",
    "scripts/ci_path_filter.py",
    ".github/workflows/ci.yml",
    "backend/pyproject.toml",
    "backend/uv.lock",
    "backend/db.py",
    "backend/main.py",
    "backend/application.py",
    "backend/migrations/",
    "backend/models/",
)

MEDIA_BACKEND_TOKENS = (
    "jellyfin",
    "emby",
    "plex",
    "nuvio",
    "stremio",
    "arvio",
    "trakt",
    "simkl",
    "mdblist",
    "bingebase",
    "steam",
    "kodi",
    "sync",
    "webhook",
    "scrobble",
    "stream",
    "watch_delivery",
    "watch_echo",
    "watch_state",
    "watchlist",
    "outbound_projection",
    "rating_projection",
    "pull_cycle",
    "connection_import",
    "import_rating",
    "media_browser",
    "media_provider_matrix",
    "cloud_push",
)


def _matches_prefix(path: str, prefixes: tuple[str, ...]) -> bool:
    for prefix in prefixes:
        if prefix.endswith("/"):
            if path.startswith(prefix):
                return True
        elif path == prefix:
            return True
    return False


def needs_media_matrix(path: str) -> bool:
    normalized = path.strip().replace("\\", "/")
    if not normalized:
        return False
    if normalized == "*":
        return True
    if _matches_prefix(normalized, MEDIA_EXACT_OR_PREFIXES):
        return True
    if normalized.startswith("backend/"):
        lowered = normalized.lower()
        return any(token in lowered for token in MEDIA_BACKEND_TOKENS)
    return False


def classify_paths(paths: list[str], *, force_media: bool = False) -> dict[str, bool]:
    cleaned = [p.strip().replace("\\", "/") for p in paths if p.strip()]
    if "*" in cleaned:
        return {"backend": True, "media": True, "frontend": True}
    backend = any(_matches_prefix(p, BACKEND_PREFIXES) for p in cleaned)
    frontend = any(_matches_prefix(p, FRONTEND_PREFIXES) for p in cleaned)
    media = (backend and force_media) or any(needs_media_matrix(p) for p in cleaned)
    return {"backend": backend, "media": media, "frontend": frontend}


def main(argv: list[str] | None = None) -> int:
    raw_args = list(sys.argv[1:] if argv is None else argv)
    force_media = "--force-media" in raw_args
    explicit_paths = [arg for arg in raw_args if arg != "--force-media"]
    paths = sys.stdin.read().splitlines() if not explicit_paths else explicit_paths
    result = classify_paths(paths, force_media=force_media)
    for key in ("backend", "media", "frontend"):
        print(f"{key}={'true' if result[key] else 'false'}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
