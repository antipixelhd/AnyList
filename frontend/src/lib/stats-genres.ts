import { mountMediaGroups } from './stats-media-groups';
import { genreBrowseHref, genreSort, rankedGenres } from './stats-genres-data';
import { rankedStudios } from './stats-studios-data';

export function mountGenres(root: HTMLElement, settleScroll: (card: HTMLElement) => void) {
  return mountMediaGroups(root, { section: 'genres', prefix: 'genre', parameter: 'sort',
    rows: data => root.dataset.domain==='game'?data.genres||[]:rankedGenres(data.genres || [], genreSort(root.dataset.genreSort)),
    href: (row, data) => genreBrowseHref(row, data.media_type) }, settleScroll);
}
export function mountStudios(root: HTMLElement, settleScroll: (card: HTMLElement) => void, section: 'studios' | 'developers' | 'publishers') {
  return mountMediaGroups(root, { section, prefix: 'studio', parameter: 'studio_sort',
    rows: data => root.dataset.domain==='game'?data.studios||[]:rankedStudios(data.studios || [], genreSort(root.dataset.studioSort)),
    href: row => row.href }, settleScroll);
}
