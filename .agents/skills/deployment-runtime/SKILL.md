---
name: deployment-runtime
description: Manage AnyList deployment, runtime environments, database migrations, publishing, or VPS operations. Use when the task changes where or how the app runs. Do not use for ordinary feature coding, isolated tests, or local refactors.
---

# Deployment and runtime

Use the repository's runtime intentionally and keep environment boundaries explicit.

Use this skill when deployment, branch/environment selection, a schema migration, publishing, or VPS access is part of the task. Do not load it merely because a normal code change will eventually be committed.

## Branches and modes

- `main` is public production at anylist.win.
- `beta` is persistent staging and the default target for staging work.
- `development-1` and `development-2` are disposable isolated development slots.
- Use `npm run dev` for active editing.
- For production-like frontend checks, run `npm run build` followed by `node scripts/serve.mjs`.
- Check the current branch before editing. Follow the user's requested branch or environment when they provide one.

## Database and secrets

- Apply a database migration before finishing any database schema change.
- For implementation/fix tasks targeting `beta` that include migrations or backfills, deploy required code first and run the apply step on `beta` directly by default instead of handing back a manual command (only stop at dry-run/read-only when explicitly requested or on an unmerged feature branch not yet targeting `beta`). Leave `main` (production) untouched unless explicitly requested.
- Tests and DB benchmarks use a disposable PostgreSQL database (spin up an ephemeral local Docker `postgres:16` container if `STATISTICS_TEST_DATABASE_URL` is unset). Never point tests or benchmarks at preview, `beta`, or production data.
- Read VPS connection details from the local `.env` (or the main checkout's `.env` when running in a git worktree) only when required. Never print, commit, paste, or log credentials, tokens, or connection strings.
- Keep `.env.providers` and `.cloud-runtime` out of Git.

## Changes and publishing

- Commit completed features, bug fixes, and verification work when the user has asked for commits or the repository workflow requires them.
- Leave narrowly requested edits open when the user wants to inspect them first.
- Push only when the user explicitly requests it or has already authorized that publishing step.
- Before a push, inspect the diff, branch, and status for secrets, generated files, and unrelated changes.

## Release verification

Choose checks proportional to the change. Verify the actual authenticated beta page for browser-facing changes. Separate local production-like checks from live beta checks and describe which one was run.
