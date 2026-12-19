---
name: frontend-performance
description: Verify AnyList startup, reload restoration, first paint, fonts, navigation restoration, or browser performance when those are task acceptance criteria. Do not use for ordinary UI edits or tests with no loading or restoration impact.
---

# AnyList frontend performance

Verify behavior on the actual authenticated details and profile pages. A standalone fixture, top-of-page reload, or successful build alone does not establish page stability.

Load this skill when the task changes or investigates startup, loading, scroll/history restoration, font layout, navigation lifecycle, or measurable browser performance.

## Reload and navigation

- Test the first reload from a nonzero scroll position, repeated reloads, cold and warm font caches, mobile and desktop widths, and back/forward navigation when the change could affect startup or restoration.
- Keep native reload restoration enabled on the outgoing idle document. Let Astro own restoration during route preparation and history traversal, then return to native mode after page load completes.
- Apply initial list-tab alignment only to new visits. Inline initializers and after-swap handlers must not override reload or history positions.

## Fonts and first paint

- Preload primary body and navigation fonts through the shared layout component.
- Do not gate essential font weights on route names or opt-in page props.
- Measure rendered text dimensions as well as computed font sizes because fallback swaps can alter layout.
- Check primary content, navigation, and relevant images in the real page before calling the change complete.

## Evidence

Record the page, viewport, auth state, cache state, and navigation path used for checks. Distinguish controlled local measurements from live-provider and browser download/decode behavior. Do not hide the page to mask initialization or restoration errors.

For broad web performance audits, also use the existing `web-perf` skill. For retrieval, ranking, filtering, enrichment, pagination, or result-loading changes, use `search-results-performance`.
