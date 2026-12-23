# Working rules

User instructions and task-specific decisions take precedence over these repository defaults. Keep changes within the requested scope and do not rewrite unrelated code or documentation.

## Repository workflow

- Check the current branch and working tree before editing.
- Work on `beta` by default unless the user names another branch or environment.
- Commit completed features, tests, verifications, and bug fixes by default. Leave specifically requested inspection edits open until the user confirms them.
- Push any commits
- Before committing or pushing, inspect the diff and status for secrets, generated files, and unrelated changes.
- Pushing to `beta` automatically deploys and runs Alembic migrations (`alembic upgrade heads` via `.github/workflows/preview-deploy.yml` and `ops/preview/controller.py`, with an automatic pre-migration `pg_dump` snapshot). Only standalone data backfill scripts outside Alembic need to be run manually on `beta` after deploy (unless dry-run/read-only or an unmerged feature-branch-only task was requested). Leave `main` (production) untouched unless explicitly requested.

## Local environment and worktrees

- Keep `.env` only in the main workspace root (the parent of `git rev-parse --git-common-dir`). In git worktrees, read the shared `.env` from the main workspace rather than creating a local copy.
- Use the repository Python virtualenv (`.venv\Scripts\python.exe` on Windows or `.venv/bin/python` on Unix, resolving from the main workspace root in worktrees) instead of global `python`. Run backend `unittest` commands from `backend/`.

## Durable product invariants

- Preserve complete domain data while rendering large collections progressively. Display limits must not become storage limits.
- Keep optimistic user state stable while background work runs. Do not overwrite pending writes or usable content.
- Keep private viewer state separate from shared public metadata and provider evidence.
- Bound expensive work and keep it off the event loop on the shared VPS.
- Make page initialization repeat-safe. Clean up observers, timers, and requests when views change.
- Share browser-locale date and time formatting. Keep calendar dates zone-free, timestamps local, and API values ISO.
- Measure real bottlenecks before adding complexity. Distinguish controlled preview measurements from production behavior.

## Testing and data safety

- Use existing neighboring tests as the primary guide. Backend tests use Python `unittest`, including `IsolatedAsyncioTestCase`. Frontend tests use `node:test`.
- Tests and DB benchmarks use a separate disposable PostgreSQL database (`anylist_test...`). If `STATISTICS_TEST_DATABASE_URL` is unset, spin up an ephemeral local Docker `postgres:16` container (and remove it afterward) rather than skipping PostgreSQL tests or benchmarks. Never point tests or benchmarks at preview, `beta`, or production data.
- Never print, commit, paste, or log credentials, tokens, private keys, or connection strings.
- Keep `.env.providers` and `.cloud-runtime` out of Git.

## Start with the task

Read only the source files and documentation needed for the requested change. No phase or historical document is mandatory reading.

Optional references include `docs/agents/BACKEND.md` for backend structure and `docs/agents/FRONTEND-STYLES.md` for shared styles and layout conventions.
