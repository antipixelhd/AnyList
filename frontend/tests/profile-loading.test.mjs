import assert from 'node:assert/strict';
import test from 'node:test';
import { profileLoadingFrame } from '../src/lib/profile-loading.ts';

function fakeButton(section) {
  const classes = new Set();
  const attrs = new Map();
  return {
    dataset: { section },
    classList: {
      toggle(name, on) {
        if (on) classes.add(name);
        else classes.delete(name);
      },
      contains(name) {
        return classes.has(name);
      },
    },
    setAttribute(name, value) {
      attrs.set(name, String(value));
    },
    getAttribute(name) {
      return attrs.get(name);
    },
  };
}

function fakeNav(domains, templates = {}) {
  return {
    dataset: { mediaDomains: JSON.stringify(domains) },
    querySelector(selector) {
      const node = templates[selector];
      return node ? { content: { firstElementChild: { cloneNode: () => node } } } : null;
    },
  };
}

test('overview loading skeleton adapts to media domain flags', () => {
  const screenNodes = [{ hidden: false }, { hidden: false }];
  const gamesNode = { hidden: true };
  const summarySection = { hidden: false };
  const frame = {
    querySelectorAll(selector) {
      return selector === '[data-loading-overview-screen]' ? screenNodes : [];
    },
    querySelector(selector) {
      if (selector === '[data-loading-overview-games]') return gamesNode;
      if (selector === '[data-loading-overview-summary]') return summarySection;
      return null;
    },
  };
  const nav = fakeNav(
    { show_movies_series: false, show_games: true, can_access_games: true },
    { '[data-profile-summary-loading="overview"]': frame },
  );
  const result = profileLoadingFrame('overview', new URL('https://example.test/user/alice'), nav);
  assert.equal(result, frame);
  assert.deepEqual(screenNodes.map(node => node.hidden), [true, true]);
  assert.equal(gamesNode.hidden, false);
  assert.equal(summarySection.hidden, false);
});

test('favorites and library loading skeletons adapt headings to combine_lists and domains', () => {
  const favHeading = { textContent: '' };
  const favFrame = { querySelector: selector => selector === '[data-loading-favorites-heading]' ? favHeading : null };
  const libHeading = { textContent: '' };
  const libFrame = { querySelector: selector => selector === '[data-loading-library-heading]' ? libHeading : null };

  const splitNav = fakeNav(
    { show_movies_series: true, show_games: false, combine_lists: false },
    {
      '[data-profile-summary-loading="favorites"]': favFrame,
      '[data-profile-summary-loading="library"]': libFrame,
    },
  );
  profileLoadingFrame('favorites', new URL('https://example.test/user/alice/favorites'), splitNav);
  profileLoadingFrame('library', new URL('https://example.test/user/alice/library'), splitNav);
  assert.equal(favHeading.textContent, 'Movies');
  assert.equal(libHeading.textContent, 'Movies');

  const gamesOnlyNav = fakeNav(
    { show_movies_series: false, show_games: true, can_access_games: true, combine_lists: true },
    { '[data-profile-summary-loading="favorites"]': favFrame },
  );
  profileLoadingFrame('favorites', new URL('https://example.test/user/alice/favorites'), gamesOnlyNav);
  assert.equal(favHeading.textContent, 'Games');
});

test('social loading skeleton highlights the requested section from URL params', () => {
  const buttons = ['following', 'followers', 'search'].map(fakeButton);
  const frame = {
    querySelectorAll(selector) {
      return selector === '[data-profile-section-selector] [data-section]' ? buttons : [];
    },
  };
  const nav = fakeNav({}, { '[data-profile-summary-loading="social"]': frame });

  profileLoadingFrame('social', new URL('https://example.test/user/alice/social?section=followers'), nav);
  assert.deepEqual(buttons.map(button => [button.dataset.section, button.classList.contains('is-selected'), button.getAttribute('aria-pressed')]), [
    ['following', false, 'false'],
    ['followers', true, 'true'],
    ['search', false, 'false'],
  ]);

  profileLoadingFrame('social', new URL('https://example.test/user/alice/social?q=bob'), nav);
  assert.deepEqual(buttons.map(button => [button.dataset.section, button.classList.contains('is-selected'), button.getAttribute('aria-pressed')]), [
    ['following', false, 'false'],
    ['followers', false, 'false'],
    ['search', true, 'true'],
  ]);
});
