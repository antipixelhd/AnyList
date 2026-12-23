---
name: frontend-design
description: Apply AnyList visual and interaction conventions when changing or reviewing visible UI appearance or behavior. Use for layout, styling, control states, responsive behavior, motion, or interaction polish. Do not use for logic-only, data-fetching, test, or markup refactor work.
---

# AnyList frontend design

Preserve AnyList's clean hierarchy and existing design language. Make the next useful interaction obvious without filling the interface with micro-copy, badges, subtitles, or tiny metadata.

Load this skill when the user-visible appearance or interaction is part of the task. A frontend file by itself is not a trigger.

## Interaction conventions

- Use color, background, opacity, and motion for active states where they fit the existing component.
- Do not add decorative outlines or borders to active and focused states.
- AnyList intentionally does not target keyboard accessibility conventions. Do not introduce generic keyboard-focus rings, ARIA-driven visual treatments, or accessibility-oriented interaction changes unless the user specifically asks for them.
- Keep list-editor controls on their shared field background during focus and selection, including composite controls.
- Avoid square or rectangular tap-highlight treatments on mobile controls.
- For icon hover states, color the icon cleanly without placing it in a square hover box.
- Disable native touch tap highlights only where the product's existing interaction style requires it, and preserve intentional control states.
- Use subtle motion that matches surrounding UI. Respect existing reduced-motion behavior when it is already implemented.

## Implementation

- Reuse shared components, tokens, and layout primitives before adding one-off styles.
- Audit all stylesheets and CSS cascade order when mounting a component on a different route. Route-scoped CSS (such as `game-list.css` or `app-bar.css`) may be absent or load after `tracker-settings.css` in `tracker.css`, causing missing rules (e.g., mobile-only labels leaking on desktop) or specificity overrides.
- Visually verify UI changes on the real route with the real layout and full stylesheet bundle—never on a stripped-down `/dev` stub that omits `TrackerSettings`, `BaseLayout`, `AppBar`, or body classes. For authenticated routes where local login is unavailable, use `beta-browser-verification` instead of a synthetic standalone page.
- Inspect rendered screenshots critically at desktop and mobile widths for text overflow, zero-gap nav items, overlapping cells, unintended indents, or broken placeholders before declaring done.
- Keep responsive behavior intentional at desktop and mobile widths.
- Prefer concrete fixes to lifecycle, state, layout, or data-flow problems over visual patches that hide them.
