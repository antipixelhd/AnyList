---
name: media-artwork
description: Handle AnyList media artwork and public image behavior. Use when adding or changing posters, backgrounds, portraits, character art, galleries, image loading, artwork caching, or share previews. Do not use for detail-page work with no image or preview behavior.
---

# AnyList media and artwork

Prioritize the next interaction. Metadata, user state, the primary poster, and the background come before detail portraits, character art, and optional galleries.

Load this skill only when image identity, loading, caching, enrichment, gallery exposure, or public preview metadata is part of the change.

## Loading and identity

- Reuse canonical image identities, responsive URLs, and decoded images across views.
- Reuse the same image URL and decoded image rather than downloading a second size to warm an editor.
- Show one small artwork preview quickly. Load extra gallery images only when exposed or selected.
- Keep browser caching enabled for public images. Keep private data private.
- Reveal the correct image when it is ready. Never flash the previous entry's background during entry switches.
- Keep optional disk caching bounded and favor primary images over extras.
- Preserve selected artwork and pending user writes while background enrichment runs.

## Public metadata

- When adding a detail page for a media item or entity, extend custom share-link metadata and preview images.
- Include anonymous crawler coverage and privacy checks for those public previews.
- Send public images directly to the provider CDN. Use the server only when it is required for authorization, transformation, or another concrete product need.

## Domain completeness

- Progressive rendering is a display strategy. Do not turn preview limits into storage limits.
- Keep primary metadata and usable cast projections independent from optional portraits, galleries, prices, and career enrichment.
- Request missing portraits for visible people and expose character art or extra galleries on demand.

## Verification

Check real requests and repeat entry switches. Verify that cached images, pending state, and selected artwork survive enrichment and navigation.
