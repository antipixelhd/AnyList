---
name: beta-browser-verification
description: Run authenticated AnyList beta browser checks when real staging behavior is required. Use for beta-only UI verification, authenticated regression checks, exploratory QA, or live request inspection. Do not use for unit tests, local browser checks, or code review without beta access.
---

# Authenticated beta browser verification

Use an isolated browser session. Read `ANYLIST_BETA_TEST_EMAIL` and `ANYLIST_BETA_TEST_PASSWORD` from the local `.env` only when needed. Never print, paste into logs, commit, or include credentials in screenshots or reports.

Load this skill only when the task requires a real authenticated beta session or beta-only network and navigation behavior.

## Environment safety

- Confirm the browser is pointed at beta before signing in.
- Never run tests against preview or production data.
- Do not mutate real user data. Use the designated beta test account and clean up temporary state when the task requires it.
- Keep browser profiles and session artifacts isolated from the user's normal session.

## Verification

- Start from the real authenticated route affected by the change.
- Check the primary interaction, loading and error states, responsive behavior, and relevant navigation transitions.
- For startup changes, include nonzero-scroll reload, repeated reload, mobile and desktop, cold and warm cache, and back/forward where applicable.
- Inspect actual network requests when image, enrichment, caching, or provider behavior is part of the task.
- Record what was tested and distinguish observed beta behavior from local or mocked results.

Use `agent-browser` for browser automation when available. Use the repository's neighboring tests as the primary guide for backend and frontend automated checks.
