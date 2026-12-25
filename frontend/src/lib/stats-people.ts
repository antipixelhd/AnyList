import type { ActorGroup, ActorTitle, StaffGroup, StaffTitle, Overview } from './stats-overview-data';
import { displayNumber, statsCardSignature } from './stats-overview-data';
import { genreSort, genreTime } from './stats-genres-data';
import { actorArtwork, actorTitleImages, hasCharacterImages, rankedActors } from './stats-actors-data';
import { setPanelUrl } from './profile-panel';
import { personTitleLabel, rankedStaff } from './stats-staff-data';
import { carousel } from './stats-carousel';
import type { createStatisticsArtwork } from './stats-artwork';
import { createStatsCardMotion } from './stats-card-motion';

export function mountPeople(root: HTMLElement, section: 'actors' | 'staff', settleScroll: (card: HTMLElement) => void, setArtwork: ReturnType<typeof createStatisticsArtwork>) {
  const prefix = section === 'staff' ? 'staff' : 'actor';
  const titleImage = (title: ActorTitle | StaffTitle, mode: 'media' | 'characters') => 'roles' in title ? title.poster : actorTitleImages(title, mode);
  const grid = root.querySelector<HTMLElement>(`[data-${section}-grid]`)!;
  const template = root.querySelector<HTMLTemplateElement>(`[data-${prefix}-card-template]`)!;
  const posterTemplate = root.querySelector<HTMLTemplateElement>('[data-genre-poster-template]')!;
  const reduced = matchMedia('(prefers-reduced-motion: reduce)'), events = new AbortController();
  const carousels = new Map<HTMLElement, ReturnType<typeof carousel>>();
  const updateCards = createStatsCardMotion(grid, reduced, events.signal, settleScroll);
  let overview: Overview | null = null;
  const query = <T extends HTMLElement = HTMLElement>(card: HTMLElement, selector: string) => card.querySelector<T>(selector)!;
  function createCard(row: ActorGroup | StaffGroup, sig: string) {
    const card = template.content.firstElementChild!.cloneNode(true) as HTMLElement;
    card.dataset[`${prefix}Key`] = row.key; card.dataset[`${prefix}Signature`] = sig; card.setAttribute('aria-label', row.label);
    const link = query<HTMLAnchorElement>(card, `[data-${prefix}-link]`); link.textContent = row.label; link.href = row.href; link.title = row.label;
    const portrait = query<HTMLAnchorElement>(card, `[data-${prefix}-portrait]`); portrait.href = row.href; portrait.setAttribute('aria-label', row.label);
    query(card, `[data-${prefix}-count]`).textContent = displayNumber(row.titles);
    query(card, `[data-${prefix}-score]`).textContent = displayNumber(row.mean_score, 2);
    query(card, `[data-${prefix}-time]`).textContent = genreTime(row);
    const track = query(card, '[data-genre-track]'); track.setAttribute('aria-label', `Highest-rated ${row.label} titles`);
    track.replaceChildren(...row.top_titles.map(title => {
      const link = posterTemplate.content.firstElementChild!.cloneNode(true) as HTMLAnchorElement;
      link.dataset[`${prefix}TitleKey`] = title.key; link.href = title.href; link.setAttribute('aria-label', personTitleLabel(title));
      query(link, '.stats-genre-tooltip').textContent = personTitleLabel(title);
      return link;
    }));
    query(card, `[data-${prefix}-scroll="-1"]`).setAttribute('aria-label', `Previous ${row.label} titles`);
    query(card, `[data-${prefix}-scroll="1"]`).setAttribute('aria-label', `Next ${row.label} titles`);
    return card;
  }
  function render(next: Overview | null, animate = false) {
    overview = next;
    const existing = new Map([...grid.querySelectorAll<HTMLElement>(`[data-${prefix}-key]`)].map(card => [card.dataset[`${prefix}Key`], card]));
    const rows=root.dataset.domain==='game'?(section==='staff'?next?.staff||[]:next?.actors||[]):section === 'staff' ? rankedStaff(next?.staff || [], genreSort(root.dataset.staffSort)) : rankedActors(next?.actors || [], genreSort(root.dataset.actorSort));
    const available = hasCharacterImages(next?.actors || []);
    const mode = actorArtwork(root.dataset[`${prefix}Artwork`]);
    const cards = rows.map((row, index) => {
      let card = existing.get(row.key);
      const sig = statsCardSignature(row);
      if (!card || card.dataset[`${prefix}Signature`] !== sig) card = createCard(row, sig);
      setArtwork(query(card, `[data-${prefix}-portrait]`), row.image, row.label, 'portrait');
      const rank = query(card, `[data-${prefix}-rank]`); rank.textContent = String(index+1+Number(root.dataset.statsRankOffset||0)); rank.setAttribute('aria-label', `Rank ${index + 1}`);
      const posters = query(card, '[data-genre-track]').children;
      row.top_titles.forEach((title, i) => setArtwork(posters[i] as HTMLElement, titleImage(title, mode), title.title, 'person-poster'));
      return card;
    });
    for (const [card, controller] of carousels) if (!cards.includes(card)) { setArtwork.release(card); controller.stop(); carousels.delete(card); }
    updateCards(cards, animate && (root.dataset.statsPanelSection || root.dataset.section) === section);
    cards.forEach(card => {
      if (!carousels.has(card)) carousels.set(card, carousel(query(card, '[data-genre-track]'), reduced)); else carousels.get(card)!.bounds();
    });
    root.querySelector<HTMLElement>(`[data-${section}-empty]`)!.hidden = rows.length > 0;
    root.querySelectorAll<HTMLButtonElement>(`button[data-${prefix}-sort]`).forEach(b => b.setAttribute('aria-pressed', String(b.dataset[`${prefix}Sort`] === root.dataset[`${prefix}Sort`])));
    root.querySelectorAll<HTMLButtonElement>(`button[data-${prefix}-artwork]`).forEach(b => {
      b.disabled = b.dataset[`${prefix}Artwork`] === 'characters' && !available;
      b.setAttribute('aria-pressed', String(b.dataset[`${prefix}Artwork`] === mode));
    });
  }
  root.addEventListener('click', event => {
    const button = (event.target as Element).closest<HTMLButtonElement>(`button[data-${prefix}-sort],button[data-${prefix}-artwork],[data-${prefix}-scroll]`);
    if (!button) return;
    if (button.dataset[`${prefix}Sort`] || button.dataset[`${prefix}Artwork`]) {
      const url = new URL(location.href);
      if (button.dataset[`${prefix}Sort`]) { root.dataset[`${prefix}Sort`] = genreSort(button.dataset[`${prefix}Sort`]); url.searchParams.set(`${prefix}_sort`, root.dataset[`${prefix}Sort`]!); }
      if (button.dataset[`${prefix}Artwork`]) { root.dataset[`${prefix}Artwork`] = actorArtwork(button.dataset[`${prefix}Artwork`]); url.searchParams.set('artwork', root.dataset[`${prefix}Artwork`]!); }
      setPanelUrl(root,url,true); root.dispatchEvent(new CustomEvent('statistics-url-change')); render(overview, !!button.dataset[`${prefix}Sort`]);
    } else carousels.get(button.closest<HTMLElement>('.stats-actor-card')!)?.scroll(Number(button.dataset[`${prefix}Scroll`]));
  }, { signal: events.signal });
  return { render, stop() { events.abort(); carousels.forEach(c => c.stop()); carousels.clear(); } };
}
