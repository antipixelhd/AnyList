import {residentListFresh, type ListIndexResponse, type ListIndexRow} from './profile-list-index.ts';

export type CompareSort = 'target' | 'viewer';
export type CompareDomain = 'screen' | 'game';

export type CompareEntry = {
  id: number;
  status: string;
  score: number | null;
  compareScore: number | null;
  title: string;
  year: string | null;
  genres: string[];
  favorite: boolean;
  compareFavorite: boolean;
  rank: number;
  base: number | null;
};

export type ViewerCompareData = {
  scores: Map<number, number>;
  favorites: Set<number>;
};

export type CompareFilterInput = {
  status?: string;
  q?: string;
  genre?: string;
  year?: string;
  favorites?: boolean;
  showAll: boolean;
  sort: CompareSort;
};

export type CompareSelection = {
  groups: Map<string, CompareEntry[]>;
  total: number;
  statusCounts: Record<string, number>;
  groupCounts: Record<string, number>;
  orderedIds: number[];
};

export function extractViewerCompareData(rows: ReadonlyArray<ListIndexRow>): ViewerCompareData {
  const present = new Set<number>();
  for (const row of rows) present.add(row[0]);
  const scores = new Map<number, number>();
  const favorites = new Set<number>();
  for (const row of rows) {
    const [id, , , score, , , , , favorite, base] = row;
    if (base != null && !present.has(base)) continue;
    if (score != null) scores.set(id, score);
    if (favorite) favorites.add(id);
  }
  return {scores, favorites};
}

export function extractViewerScores(rows: ReadonlyArray<ListIndexRow>): Map<number, number> {
  return extractViewerCompareData(rows).scores;
}

export function selectCompareGroups(
  targetRows: ReadonlyArray<ListIndexRow>,
  statuses: ReadonlyArray<readonly [string, string]>,
  viewerScores: ReadonlyMap<number, number | null>,
  filter: CompareFilterInput,
  scoreFallback?: (id: number) => number | null | undefined,
  viewerFavorites?: ReadonlySet<number>,
): CompareSelection {
  const present = new Set<number>();
  for (const row of targetRows) present.add(row[0]);

  const query = (filter.q || '').trim().toLowerCase();
  const genre = (filter.genre || '').trim();
  const year = (filter.year || '').trim();
  const favorites = filter.favorites === true;
  const selectedStatus = filter.status && filter.status !== 'all' ? filter.status : '';

  const eligible: CompareEntry[] = [];
  const statusCounts: Record<string, number> = {};

  for (const row of targetRows) {
    const [id, title, status, rawScore, , , rowYear, genres, favorite, base, rank] = row;
    if (base != null && !present.has(base)) continue;
    const score = rawScore ?? scoreFallback?.(id) ?? null;
    const compareScore = viewerScores.get(id) ?? null;
    if (!filter.showAll && (score == null || compareScore == null)) continue;
    if (query && !title.toLowerCase().includes(query)) continue;
    if (genre && !genres.includes(genre)) continue;
    if (year && rowYear !== year) continue;
    if (favorites && !favorite) continue;

    statusCounts[status] = (statusCounts[status] || 0) + 1;
    if (selectedStatus && status !== selectedStatus) continue;

    eligible.push({
      id,
      status,
      score,
      compareScore,
      title,
      year: rowYear,
      genres,
      favorite,
      compareFavorite: Boolean(viewerFavorites?.has(id)),
      rank,
      base,
    });
  }

  const groups = new Map<string, CompareEntry[]>();
  for (const [status] of statuses) groups.set(status, []);
  for (const entry of eligible) {
    let bucket = groups.get(entry.status);
    if (!bucket) {
      bucket = [];
      groups.set(entry.status, bucket);
    }
    bucket.push(entry);
  }

  const groupCounts: Record<string, number> = {};
  const orderedIds: number[] = [];
  const primary = (entry: CompareEntry) => (filter.sort === 'viewer' ? entry.compareScore : entry.score);
  const secondary = (entry: CompareEntry) => (filter.sort === 'viewer' ? entry.score : entry.compareScore);

  for (const [status, bucket] of groups) {
    bucket.sort((a, b) => {
      const av = primary(a);
      const bv = primary(b);
      if (av == null || bv == null) {
        if (av !== bv) return av == null ? 1 : -1;
      } else if (av !== bv) {
        return bv - av;
      }
      const as = secondary(a);
      const bs = secondary(b);
      if (as == null || bs == null) {
        if (as !== bs) return as == null ? 1 : -1;
      } else if (as !== bs) {
        return bs - as;
      }
      if (a.rank !== b.rank) return a.rank - b.rank;
      return a.id - b.id;
    });
    if (bucket.length) {
      groupCounts[status] = bucket.length;
      for (const entry of bucket) orderedIds.push(entry.id);
    }
  }

  return {
    groups,
    total: orderedIds.length,
    statusCounts,
    groupCounts,
    orderedIds,
  };
}

export function shouldScrollToListTop(
  currentScrollY: number,
  listTop: number,
  compareTotalHeight: number,
  viewportHeight: number,
): boolean {
  if (currentScrollY <= listTop + 140) return false;
  if (compareTotalHeight <= 0) return true;
  if (currentScrollY > listTop + Math.max(0, compareTotalHeight - viewportHeight * 0.45)) return true;
  return true;
}

type CachedViewerCompare = {
  userId: string;
  scores: Map<number, number>;
  favorites: Set<number>;
  checkedAt: number;
};

const viewerCache = new Map<string, CachedViewerCompare>();
let viewerCacheOwner = '';

function cacheKey(domain: CompareDomain, scope: string) {
  return `${domain}:${domain === 'game' ? 'game' : scope}`;
}

function ensureCacheOwner(userId: string) {
  if (viewerCacheOwner !== userId) {
    viewerCache.clear();
    viewerCacheOwner = userId;
  }
}

export function publishViewerCompareIndex(
  userId: string | undefined,
  domain: CompareDomain,
  scope: string,
  snapshot: ListIndexResponse | undefined,
  now = Date.now(),
) {
  if (!userId || userId === 'anonymous' || !snapshot?.complete || snapshot.title_filters_only) return;
  ensureCacheOwner(userId);
  const {scores, favorites} = extractViewerCompareData(snapshot.results);
  viewerCache.set(cacheKey(domain, scope), {
    userId,
    scores,
    favorites,
    checkedAt: now,
  });
}

export function readViewerCompareData(
  userId: string | undefined,
  domain: CompareDomain,
  scope: string,
  maxAgeMs: number,
  now = Date.now(),
): ViewerCompareData | undefined {
  if (!userId || userId === 'anonymous') return undefined;
  ensureCacheOwner(userId);
  const direct = viewerCache.get(cacheKey(domain, scope));
  if (direct && residentListFresh(direct.checkedAt, maxAgeMs, now)) {
    return {scores: direct.scores, favorites: direct.favorites};
  }
  // A viewer's combined screen index covers both movie and series IDs.
  if (domain === 'screen' && scope !== 'all') {
    const combined = viewerCache.get(cacheKey('screen', 'all'));
    if (combined && residentListFresh(combined.checkedAt, maxAgeMs, now)) {
      return {scores: combined.scores, favorites: combined.favorites};
    }
  }
  return undefined;
}

export function readViewerCompareScores(
  userId: string | undefined,
  domain: CompareDomain,
  scope: string,
  maxAgeMs: number,
  now = Date.now(),
): Map<number, number> | undefined {
  return readViewerCompareData(userId, domain, scope, maxAgeMs, now)?.scores;
}

export function updateViewerCompareScore(
  userId: string | undefined,
  domain: CompareDomain,
  id: number,
  score: number | null,
  listed: boolean,
  favorite?: boolean,
) {
  if (!userId || userId === 'anonymous' || viewerCacheOwner !== userId) return;
  const prefix = `${domain}:`;
  for (const [key, entry] of viewerCache) {
    if (!key.startsWith(prefix)) continue;
    if (!listed || score == null) entry.scores.delete(id);
    else entry.scores.set(id, score);
    if (!listed || favorite === false) entry.favorites.delete(id);
    else if (favorite === true) entry.favorites.add(id);
  }
}

export function clearViewerCompareCache() {
  viewerCache.clear();
  viewerCacheOwner = '';
}
