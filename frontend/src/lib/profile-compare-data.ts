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
  rank: number;
  base: number | null;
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

export function extractViewerScores(rows: ReadonlyArray<ListIndexRow>): Map<number, number> {
  const present = new Set<number>();
  for (const row of rows) present.add(row[0]);
  const scores = new Map<number, number>();
  for (const row of rows) {
    const [id, , , score, , , , , , base] = row;
    if (base != null && !present.has(base)) continue;
    if (score != null) scores.set(id, score);
  }
  return scores;
}

export function selectCompareGroups(
  targetRows: ReadonlyArray<ListIndexRow>,
  statuses: ReadonlyArray<readonly [string, string]>,
  viewerScores: ReadonlyMap<number, number | null>,
  filter: CompareFilterInput,
  scoreFallback?: (id: number) => number | null | undefined,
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

type CachedViewerScores = {
  userId: string;
  scores: Map<number, number>;
  checkedAt: number;
};

const viewerCache = new Map<string, CachedViewerScores>();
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
  viewerCache.set(cacheKey(domain, scope), {
    userId,
    scores: extractViewerScores(snapshot.results),
    checkedAt: now,
  });
}

export function readViewerCompareScores(
  userId: string | undefined,
  domain: CompareDomain,
  scope: string,
  maxAgeMs: number,
  now = Date.now(),
): Map<number, number> | undefined {
  if (!userId || userId === 'anonymous') return undefined;
  ensureCacheOwner(userId);
  const direct = viewerCache.get(cacheKey(domain, scope));
  if (direct && residentListFresh(direct.checkedAt, maxAgeMs, now)) return direct.scores;
  // A viewer's combined screen index covers both movie and series IDs.
  if (domain === 'screen' && scope !== 'all') {
    const combined = viewerCache.get(cacheKey('screen', 'all'));
    if (combined && residentListFresh(combined.checkedAt, maxAgeMs, now)) return combined.scores;
  }
  return undefined;
}

export function updateViewerCompareScore(
  userId: string | undefined,
  domain: CompareDomain,
  id: number,
  score: number | null,
  listed: boolean,
) {
  if (!userId || userId === 'anonymous' || viewerCacheOwner !== userId) return;
  const prefix = `${domain}:`;
  for (const [key, entry] of viewerCache) {
    if (!key.startsWith(prefix)) continue;
    if (!listed || score == null) entry.scores.delete(id);
    else entry.scores.set(id, score);
  }
}

export function clearViewerCompareCache() {
  viewerCache.clear();
  viewerCacheOwner = '';
}
