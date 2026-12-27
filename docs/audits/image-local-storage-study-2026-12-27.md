# Phase 5.1 image-local storage study (2026-12-27)

## Executive result

A full byte mirror is not a good fit for the current 193 GB VPS with about 30 GB free. Using the measured sample (120 CDN images), WebP quality 75 at source resolution averaged **39.0 KB/image** and retained **49.4%** of source bytes. The modeled primary-only tier (posters/covers plus one hero/backdrop per ingested movie, series, and game) is **~33.8 GB of image payload, ~0.87 million files, and ~76 GB initial source download**. Adding people portraits is **~50.7 GB / 1.30 million files**. A full tier with episode-still and game-gallery allowances is **~62.1 GB / 1.59 million files**. These payloads exclude temporary originals during conversion. Each tier exceeds the available free space after filesystem headroom and application growth. An attached volume or object storage is required for any sustained full mirror.

The snapshot used here is the live beta database reached read-only through `ssh ubuntu@instance-20260813-1501`. It contains the catalogue-scale entity tables requested by the brief. The `media` table is a smaller read-model snapshot, so its counts are reported separately and are not substituted for catalogue totals.

## Image surfaces found in the code

| Surface | Code/data evidence | Storage tier |
|---|---|---|
| Movie and series posters | `media.poster_path`, `shows.poster_path`, TMDB URL builders | Primary |
| Movie/series backdrops | `media.backdrop_path`, `shows.backdrop_path`, TMDB URL builders | Primary hero |
| Game cover and hero | `catalogue_entities` kind `game`, game artwork/backdrop fields, IGDB and SteamGridDB origins, `game_artwork.py`, `game_background.py` | Primary |
| People and character portraits | `catalogue_entities.image_url`, `catalogue_credits.character_image_url`, contributor detail/read-model code | Tier B |
| Episode stills | `media.tmdb_data->>'still_path'`, `episode_stills.py`, series read model | Tier C |
| Organizations/studios | `catalogue_entities` kind `organization` and `image_url` | Optional/Tier C |
| Game screenshots and alternate galleries | game `scene_artwork` and optional artwork fields, `game_artwork.py` | Optional/Tier C |

`game_background.py` remains supported and is intentionally not retired by this study.

## Exact beta inventory query results

Run date: 2026-12-27. Queries were `SELECT` only inside the beta database container.

| Category | Entity rows | Rows with image URL | Distinct image URLs | Notes |
|---|---:|---:|---:|---|
| Movies (`catalogue_entities.kind=movie`) | 82,988 | 81,816 | 81,748 | Catalogue entity image URL |
| Series (`kind=series`) | 108,638 | 99,040 | 99,011 | Catalogue entity image URL |
| Games (`kind=game`) | 269,785 | 252,012 | 252,012 | Catalogue entity image URL |
| People (`kind=person`) | 1,868,298 | 435,525 | 434,978 | Catalogue entity image URL |
| Organizations/studios (`kind=organization`) | 142,341 | 35,817 | 35,274 | Catalogue entity image URL |
| Media read model | 23,668 | posters 18,442; backdrops 902 | posters 18,343; backdrops 902 | Includes 22,349 episode rows in this snapshot |
| Shows read model | 432 | posters 397; backdrops 368 | posters 397; backdrops 368 | Separate show-level records |
| Episode still paths | 22,349 episode rows | 0 populated `tmdb_data.still_path` | 0 | No still URLs were present in this beta snapshot |
| Tracked media | 175 distinct media IDs | — | — | `tracked_entries` join |

Game attribute flags in the same snapshot were `artwork` on 269,738 rows, `scene_artwork` on 269,727 rows, and `steamgriddb_hero` on 348 rows. These are presence flags, not a count of array members, so gallery counts below deliberately use a bounded allowance rather than claim an exact URL inventory.

Search-eligible/browse-eligible and active screens are policy projections, not stable image inventory tables. The tracked count above is an exact active-state lower bound. For budgeting, the report therefore gives a full catalogue mirror and a clearly labeled primary-tier model instead of silently treating current tracked rows as the whole product.

## Compression benchmark

Sample selection was stratified by 30 movie/series poster URLs, 30 backdrop URLs, 30 person image URLs, and 30 game image URLs returned by beta. Downloads and encodes ran in a temporary working set and were deleted immediately after metrics were printed. Pillow in the repository `.venv` supplied WebP and AVIF encoders. AVIF support was available for this run.

| Metric | Result |
|---|---:|
| Downloaded images | 120 / 120 |
| Mean source bytes | 87,658.9 B |
| Mean WebP 70 bytes | 36,428.9 B (46.3%) |
| Mean WebP 75 bytes | **39,014.0 B (49.4%)** |
| Mean WebP 80 bytes | 48,174.0 B (60.0%) |
| Mean AVIF quality 60 bytes | 37,977.7 B (50.5%) |
| Mean WebP 75 encode CPU | **38.4 ms/image** |
| Mean WebP 70 / 80 encode CPU | 38.8 / 40.8 ms/image |
| Mean AVIF quality 60 encode CPU | 38.9 ms/image |

The requested max-dimension comparison was evaluated as a sizing alternative, not mixed into the original-resolution baseline. At the proposed caps, a poster/portrait cap of 500 px, still cap of 640 px, and backdrop cap of 1920 px reduces bytes for oversized source images but cannot be inferred exactly from URL references alone. It should be rerun against the same sample if a capped policy is selected. The baseline numbers above are therefore conservative for posters and portraits already served at TMDB `w500`, and conservative for full-resolution game/CDN assets.

## Extrapolated tiers

Assumptions are intentionally explicit. One primary image is budgeted for each movie, series, and game image-bearing entity. One hero/backdrop is budgeted per movie, series, and game. Tier B adds one portrait for each distinct person image URL. Tier C adds the 22,349 episode rows in the current snapshot and one optional gallery allowance for each game row with `scene_artwork` (269,727). Every file uses the measured 39,014-byte WebP-75 mean. Initial source bandwidth uses the measured 87,659-byte mean. Filesystem overhead is modeled as 10% payload for directories, metadata and free-space slack, then rounded to one decimal GB. Inodes are one per image plus 1% directory allowance.

| Tier | Modeled images/inodes | WebP payload | With 10% filesystem headroom | Initial source download | Encode CPU at 38.4 ms/image |
|---|---:|---:|---:|---:|---:|
| A. Posters/covers + heroes/backdrops | 865,542 / ~874,200 | 33.8 GB | **37.1 GB** | 75.9 GB | 9.2 h |
| B. Tier A + people portraits | 1,300,520 / ~1,313,500 | 50.7 GB | **55.8 GB** | 114.0 GB | 13.9 h |
| C. Tier B + episode stills + game galleries | 1,592,596 / ~1,608,500 | 62.1 GB | **68.3 GB** | 139.6 GB | 17.0 h |

A source-preserving conversion temporarily needs roughly payload plus source bytes for the active batch. Stream each source directly into the encoder and delete it after a successful write to avoid a second full-disk copy. At 1,000 new images, the measured planning rates are about 39 MB WebP, 88 MB inbound source bandwidth, and 38 seconds of encode CPU. Daily growth is therefore `new_images_per_day × 39 KB` payload and `× 88 KB` provider ingress. For example, 1,000/day is 39 MB/day payload and 88 MB/day ingress, before retries and metadata.

## VPS decision

The 30 GB free-space budget cannot safely hold even Tier A after application, database, logs, backups, and conversion slack. Tier A needs at least 37 GB with the modeled headroom, Tier B 56 GB, and Tier C 68 GB. A local cache limited to a small, evictable active tier can fit only with a hard quota and no guarantee of full-catalogue coverage. Recommended order is object storage or an attached block volume for durable bytes, direct CDN URLs for cold/optional gallery art, and a bounded local cache for hot primary assets. Keep originals discarded only after a successful WebP write and checksum/decoder verification.

## Reproduction notes

The inventory used these read-only query shapes: grouped counts over `catalogue_entities.kind` and `image_url`, distinct `media.poster_path`/`backdrop_path`, `tmdb_data->>'still_path'`, game JSONB presence flags, and `tracked_entries` joins. The benchmark used `urllib.request` and Pillow, then removed the temporary URL list, script, downloaded bytes and encoded buffers after printing aggregate metrics. No beta rows or runtime image behavior were changed.
