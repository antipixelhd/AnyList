import type {SearchSection} from './quick-search-data.ts';

export type MobileTabCandidate = {
  label?: string;
  intentScore?: number;
  hasResults: boolean;
  pending: boolean;
};

const LEADING_ARTICLE_RE = /^(?:the|a|an)\s+/;
const MIN_AUTO_SCORE = 52;
const MIN_SWITCH_SCORE = 55;
const HYSTERESIS_MARGIN = 6;
const TIE_EPSILON = 2;

function normalize(value: string) {
  return value.toLowerCase().normalize('NFD').replace(/\p{M}/gu, '')
    .replace(/['’]/g, '')
    .replace(/[^\p{L}\p{N}]+/gu, ' ').trim();
}

function stripArticle(value: string) {
  return value.replace(LEADING_ARTICLE_RE, '');
}

function fallbackLexicalScore(query: string, rawLabel?: string): number {
  if (!query || !rawLabel) return 0;
  const q = stripArticle(query);
  const text = stripArticle(normalize(rawLabel));
  if (!q || !text) return 0;
  if (text === q) return 82;
  if (text.startsWith(q)) {
    return 72 + 8 * Math.min(1, q.length / Math.max(text.length, 1));
  }
  if (` ${text} `.includes(` ${q} `)) {
    return 62 + 6 * Math.min(1, q.length / Math.max(text.length, 1));
  }
  if (text.includes(q)) return 54;
  return 40;
}

function candidateScore(query: string, candidate: MobileTabCandidate): number {
  if (!candidate.hasResults) return 0;
  if (typeof candidate.intentScore === 'number' && Number.isFinite(candidate.intentScore) && candidate.intentScore > 0) {
    return candidate.intentScore;
  }
  return fallbackLexicalScore(query, candidate.label);
}

export function createMobileSearchTabs() {
  let current = '', query = '';
  let manual: SearchSection | undefined;
  let auto: SearchSection | undefined;
  let autoLockedWithResults = false;

  return {
    reset(value = '') {
      if (value && value === current) return;
      current = value;
      query = normalize(value);
      manual = undefined;
      auto = undefined;
      autoLockedWithResults = false;
    },
    select(tab: SearchSection) {
      manual = tab;
      auto = tab;
      autoLockedWithResults = true;
    },
    get selected() { return manual; },
    best(
      available: SearchSection[],
      inspect: (tab: SearchSection) => string | MobileTabCandidate | undefined,
      settled = false,
    ): SearchSection | undefined {
      if (manual && available.includes(manual)) return manual;
      if (!query || query.length < 2 || !available.length) return undefined;

      const candidates = new Map<SearchSection, MobileTabCandidate>();
      const scores = new Map<SearchSection, number>();
      let bestTab: SearchSection | undefined;
      let bestScore = 0;

      // Preserve panel order within TIE_EPSILON so genuine ties (e.g. "The Last of Us") never flicker.
      for (const tab of available) {
        const raw = inspect(tab);
        const candidate: MobileTabCandidate = typeof raw === 'string'
          ? {label: raw, hasResults: !!raw, pending: false}
          : raw ?? {hasResults: false, pending: false};
        candidates.set(tab, candidate);
        const score = candidateScore(query, candidate);
        scores.set(tab, score);
        if (candidate.hasResults && (bestTab === undefined || score > bestScore + TIE_EPSILON)) {
          bestTab = tab;
          bestScore = score;
        }
      }

      if (!bestTab) {
        return auto && available.includes(auto) ? auto : undefined;
      }

      // First automatic selection for this query.
      if (!autoLockedWithResults) {
        const anyPending = available.some(tab => candidates.get(tab)?.pending);
        if (bestScore < MIN_AUTO_SCORE && anyPending && !settled) {
          return auto && available.includes(auto) ? auto : undefined;
        }
        auto = bestTab;
        autoLockedWithResults = true;
        return bestTab;
      }

      // If the currently shown automatic tab disappeared or settled empty, switch immediately.
      const currentCand = auto ? candidates.get(auto) : undefined;
      if (!auto || !available.includes(auto) || (!currentCand?.hasResults && !currentCand?.pending)) {
        auto = bestTab;
        autoLockedWithResults = true;
        return bestTab;
      }

      if (bestTab === auto) return auto;

      // Hysteresis: while Stage 2 responses trickle in, only switch tabs when the
      // challenger clearly beats the currently displayed tab.
      const currentScore = scores.get(auto) ?? 0;
      const margin = bestScore - currentScore;
      const strongUpgrade = bestScore >= MIN_SWITCH_SCORE && (
        margin >= HYSTERESIS_MARGIN
        || (currentScore < MIN_SWITCH_SCORE && bestScore >= 60)
      );
      if (strongUpgrade) {
        auto = bestTab;
        autoLockedWithResults = true;
        return bestTab;
      }

      return auto;
    },
  };
}

export function bindSearchSwipe(dialog: HTMLDialogElement, input: HTMLInputElement | null,
  enabled: () => boolean, step: (direction: number) => void, signal: AbortSignal) {
  let start: Touch | undefined;
  dialog.addEventListener('touchstart', event => {
    start = enabled() && event.target !== input && event.touches.length === 1
      ? event.touches[0] : undefined;
  }, {passive: true, signal});
  const reset = () => { start = undefined; };
  dialog.addEventListener('touchcancel', reset, {signal});
  dialog.addEventListener('close', reset, {signal});
  dialog.addEventListener('touchend', event => {
    const origin = start;
    reset();
    if (!origin || !enabled()) return;
    const touch = Array.from(event.changedTouches).find(t => t.identifier === origin.identifier);
    if (!touch) return;
    const dx = touch.clientX - origin.clientX, dy = touch.clientY - origin.clientY;
    if (Math.abs(dx) < 45 || Math.abs(dx) < Math.abs(dy) * 1.25) return;
    event.preventDefault();
    step(dx < 0 ? 1 : -1);
  }, {passive: false, signal});
  return reset;
}
