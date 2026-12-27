# AnyList Future Roadmap & Open To-Do Items

Last updated: 2026-12-27

This document consolidates deferred architectural plans and future feature tracks that sit outside the active read-model migration. When an item from an older plan document is moved here or completed, update or retire the older document with a pointer here so agents do not work from stale plans.

---

## 1. Beta ↔ Main Environment Bridge *(Planning Only — Deferred from Read-Model 3.5)*

**Status:** Planning phase only. Do **not** implement yet. Supersedes [3.5 Post-cutover provider budgets](read-models/README.md#35-post-cutover-provider-budgets).

### Goal
Create a lightweight, explicit bridge between `beta` and `main` (production) so the two environments can:
- **Coordinate provider rate limits** (TMDB, TheTVDB, IGDB, Hardcover, RAWG, ITAD, Steam) across both deployments without either environment starving or throttling the other, while preserving strict data/credential isolation between staging and production.
- **Share diagnostic & operational telemetry** (mirror timer health, queue lag, provider cooldown/backoff windows, capacity snapshots) so operators and agents have a unified view across `beta` and `main`.
- **Keep self-hosted / single-environment installs independent:** the bridge must remain strictly opt-in; standalone AnyList installations and disposable `development-*` slots must continue operating without any bridge configured.

### Open Design Questions (To Decide Before Implementation)
1. Transport & auth boundary: local Unix socket / loopback service on the shared VPS vs authenticated Tailscale HTTP endpoint for future multi-host separation.
2. Failure mode: fail-open with conservative local fallback budgets when the bridge is unreachable, never blocking foreground reads.
3. Shared data scope: strictly aggregate counters, lease/rate-limit tokens, and anonymized health/timing diagnostics — never user data, session tokens, or private entries.

---

## 2. Profile Statistics Phase 2 & Phase 4 Contributor Statistics

**Status:** Planned. Continues [profile-statistics-anilist-plan.md](profile-statistics-anilist-plan.md), [people-characters-statistics-architecture.md](people-characters-statistics-architecture.md), and Phase 4 of [docs/read-models/README.md](read-models/README.md).

- **Genres Statistics:** Ranked genres with Count / Mean Score / Time Watched selector, all three metrics visible simultaneously, and connected title poster strips (12 rated titles per genre).
- **Actors / Staff & Studios Statistics:** Top people and studios from canonical normalized credits (`catalogue_credits`), supporting Count / Mean Score / Time Watched and Titles vs Characters views where TVDB character artwork exists.
- **Phase 4 Contributor Weighted Metrics:** Count appearances in relevant works and weighted-score metrics across ingested movies, series, and games using daily/incremental snapshots with zero foreground provider calls.

---

## 3. Books Tracking End-to-End

**Status:** Planned. Builds on the completed catalogue foundation in [catalogue-foundation.md](catalogue-foundation.md) (Open Library + Hardcover adapters, `catalogue_book_editions`, ISBN lookup, and `/books/[id]`).

- **Domain & Storage:** `BookEntry` / reading progress model (status, pages/percentage, edition link, rereads, ratings, start/finish dates) with clean work-vs-edition separation.
- **Browse & Discovery:** `/browse/books` with local-first search, ISBN lookup, and Hardcover/Open Library fallback.
- **Profile & Lists:** Profile Books tab, custom list support, and reading statistics.
- **Importers:** Goodreads, StoryGraph, and Hardcover CSV/API importers with conflict review.

---

## 4. Comprehensive GDPR Data Export & Account Deletion Engine

**Status:** Planned (required before full public production promotion per [docs/agents/GERMANY-OPERATIONS.md](agents/GERMANY-OPERATIONS.md)).

- **Full-Account Export:** Complete, deterministic machine-readable export covering movies, series, games, watch/play history, ratings, custom lists, favorites, comments, social follows, and non-secret connection metadata.
- **Account Deletion & Anonymization:** Verified cascading deletion across all user-owned tables, read-model caches, sessions, and uploaded media, backed by end-to-end disposable PostgreSQL tests.
- **Embedded Video Consent / Operational Disclosures:** Resolve the remaining Germany/GDPR legal checklist items (operator `LEGAL_*` disclosures, embedded video consent or link-out policy, backup retention periods).
