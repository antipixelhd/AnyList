import type { MediaGroup, Overview } from './stats-overview-data';
import { displayNumber, statsCardSignature } from './stats-overview-data';
import { genreSort, genreTime } from './stats-genres-data';
import type { createStatisticsArtwork } from './stats-artwork';
import { setPanelUrl } from './profile-panel';

import { carousel } from './stats-carousel';
import { createStatsCardMotion } from './stats-card-motion';

interface GroupOptions<T extends MediaGroup> {
  section: 'genres' | 'studios' | 'developers' | 'publishers'; prefix: 'genre' | 'studio'; parameter: string;
  rows: (data: Overview) => T[];
  href: (row: T, data: Overview) => string;
}
export function mountMediaGroups<T extends MediaGroup>(root: HTMLElement, options: GroupOptions<T>, settleScroll: (card: HTMLElement) => void, setArtwork: ReturnType<typeof createStatisticsArtwork>) {
  const { section, prefix, parameter } = options;
  const group = prefix === 'studio' ? 'studios' : 'genres';
  const panel = root.querySelector<HTMLElement>(`[data-stats-panel="${section}"]`)!;
  const grid = panel.querySelector<HTMLElement>(`[data-${group}-grid]`)!;
  const cardTemplate = root.querySelector<HTMLTemplateElement>(`[data-${prefix}-card-template]`)!;
  const posterTemplate = root.querySelector<HTMLTemplateElement>('[data-genre-poster-template]')!;
  const reduced = matchMedia('(prefers-reduced-motion: reduce)'), events = new AbortController();
  const carousels = new Map<HTMLElement, ReturnType<typeof carousel>>();
  let overview: Overview | null = null;
  const updateCards = createStatsCardMotion(grid, reduced, events.signal, settleScroll);
  const query = <T extends HTMLElement = HTMLElement>(card: HTMLElement, selector: string) => card.querySelector<T>(selector)!;
  function updateCard(card: HTMLElement, row: T, sig: string) {
    card.dataset[`${prefix}Key`] = row.key; card.dataset[`${prefix}Signature`] = sig; card.setAttribute('aria-label', row.label);
    query(card, `[data-${prefix}-link]`).textContent = row.label;
    query(card, `[data-${prefix}-count]`).textContent = displayNumber(row.titles);
    query(card, `[data-${prefix}-score]`).textContent = displayNumber(row.mean_score, 2);
    query(card, `[data-${prefix}-time]`).textContent = genreTime(row);
    query(card, `[data-${prefix}-no-ratings]`).hidden = row.top_titles.length > 0;
    const track = query(card, '[data-genre-track]'); track.setAttribute('aria-label', `Highest-rated ${row.label} titles`);
    const previous = Array.from(track.children) as HTMLAnchorElement[];
    const byHref = new Map(previous.map(link => [link.getAttribute('href'), link]));
    const posters = row.top_titles.map(title => {
      const link = byHref.get(title.href) ?? posterTemplate.content.firstElementChild!.cloneNode(true) as HTMLAnchorElement;
      link.href = title.href; link.setAttribute('aria-label', title.title);
      query(link, '.stats-genre-tooltip').textContent = title.title;
      return link;
    });
    if (previous.length !== posters.length || previous.some((link, index) => link !== posters[index])) {
      previous.filter(link => !posters.includes(link)).forEach(setArtwork.release);
      track.replaceChildren(...posters);
    }
    query(card, `[data-${prefix}-scroll="-1"]`).setAttribute('aria-label', `Previous ${row.label} titles`);
    query(card, `[data-${prefix}-scroll="1"]`).setAttribute('aria-label', `Next ${row.label} titles`);
  }
  function render(next: Overview | null, animate = false) {
    overview = next;
    const existing = new Map([...grid.querySelectorAll<HTMLElement>(`[data-${prefix}-key]`)].map(card => [card.dataset[`${prefix}Key`], card]));
    const rows = next ? options.rows(next) : [];
    const cards = rows.map((row, index) => {
      const card = existing.get(row.key) ?? cardTemplate.content.firstElementChild!.cloneNode(true) as HTMLElement;
      const sig = statsCardSignature(row);
      if (card.dataset[`${prefix}Signature`] !== sig) updateCard(card, row, sig);
      const posters = query(card, '[data-genre-track]').children;
      row.top_titles.forEach((title, i) => setArtwork(posters[i] as HTMLElement, title.poster, title.title));
      const link = query<HTMLAnchorElement>(card, `[data-${prefix}-link]`); link.href = options.href(row, next!);
      const rank = query(card, `[data-${prefix}-rank]`); rank.textContent = String(index+1+Number(root.dataset.statsRankOffset||0)); rank.setAttribute('aria-label', `Rank ${index + 1}`);
      return card;
    });
    for (const [card, controller] of carousels) if (!cards.includes(card)) { setArtwork.release(card); controller.stop(); carousels.delete(card); }
    updateCards(cards, animate && root.dataset.section === section);
    cards.forEach(card => {
      if (!carousels.has(card)) carousels.set(card, carousel(query(card, '[data-genre-track]'), reduced));
      else carousels.get(card)!.bounds();
    });
    panel.querySelector<HTMLElement>(`[data-${group}-empty]`)!.hidden = rows.length > 0;
    panel.querySelectorAll<HTMLButtonElement>(`button[data-${prefix}-sort]`).forEach(button => button.setAttribute('aria-pressed', String(button.dataset[`${prefix}Sort`] === root.dataset[`${prefix}Sort`])));
  }
  root.addEventListener('click', event => {
    const button = (event.target as Element).closest<HTMLButtonElement>(`button[data-${prefix}-sort],[data-${prefix}-scroll]`);
    if (!button || !panel.contains(button)) return;
    if (button.dataset[`${prefix}Sort`]) {
      root.dataset[`${prefix}Sort`] = genreSort(button.dataset[`${prefix}Sort`]);
      const url = new URL(location.href); url.searchParams.set(parameter, root.dataset[`${prefix}Sort`]!); setPanelUrl(root,url,true);
      root.dispatchEvent(new CustomEvent('statistics-url-change'));
      render(overview, true);
    } else {
      const card = button.closest<HTMLElement>('.stats-genre-card')!;
      carousels.get(card)?.scroll(Number(button.dataset[`${prefix}Scroll`]));
    }
  }, { signal: events.signal });
  return { render, stop() { events.abort(); carousels.forEach(c => c.stop()); carousels.clear(); } };
}
