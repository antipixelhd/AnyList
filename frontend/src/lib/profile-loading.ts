import {listFilterLabel} from './list-filter-label.ts';
import { gameStatuses } from './game-editor-data.ts';
import { mediaDomains } from './media-domains.ts';
import { profileListQuery } from './profile-list-query.ts';
import { statuses } from './tracking-statuses.ts';
import { statisticsSection, statisticsSectionLabel } from './unified-statistics-data.ts';
import { isProfileList, isProfileSummary } from './profile-panel.ts';

export function profileLoadingFrame(kind: string, url: URL, nav: HTMLElement) {
  const game = kind === 'games';
  const statistics = kind.startsWith('stats');
  const summary = isProfileSummary(kind);
  const template = nav.querySelector<HTMLTemplateElement>(summary
    ? `[data-profile-summary-loading="${kind}"]`
    : statistics
      ? '[data-profile-stats-loading]'
      : `[data-profile-list-loading="${game ? 'game' : 'screen'}"]`);
  const frame = template ? template.content.firstElementChild?.cloneNode(true) as HTMLElement | undefined : undefined;
  if (!frame) {
    const fallback=document.createElement('section');
    fallback.className='page-width profile-loading-frame profile-summary-loading';
    fallback.dataset.profileLoading='';
    fallback.toggleAttribute('data-list-loading',isProfileList(kind));
    fallback.setAttribute('aria-busy','true');
    fallback.setAttribute('aria-label',summary?`Loading ${kind}`:statistics?'Loading statistics':'Loading list');
    for(const name of ['pending-group-title','profile-summary-placeholder']){
      const surface=document.createElement('div');
      surface.className=`loading-surface ${name}`;
      surface.setAttribute('aria-hidden','true');
      fallback.append(surface);
    }
    return fallback;
  }
  if (summary) {
    const preferences = mediaDomains(JSON.parse(nav.dataset.mediaDomains || '{}'));
    if (kind === 'overview') {
      frame.querySelectorAll<HTMLElement>('[data-loading-overview-screen]').forEach(node => {
        node.hidden = !preferences.show_movies_series;
      });
      const games = frame.querySelector<HTMLElement>('[data-loading-overview-games]');
      if (games) games.hidden = !preferences.show_games;
      const summarySection = frame.querySelector<HTMLElement>('[data-loading-overview-summary]');
      if (summarySection) summarySection.hidden = !preferences.show_movies_series && !preferences.show_games;
    } else if (kind === 'favorites') {
      const heading = frame.querySelector<HTMLElement>('[data-loading-favorites-heading]');
      if (heading) {
        heading.textContent = preferences.show_movies_series
          ? (preferences.combine_lists ? 'Movies & Series' : 'Movies')
          : preferences.show_games ? 'Games' : 'Favorites';
      }
    } else if (kind === 'library') {
      const heading = frame.querySelector<HTMLElement>('[data-loading-library-heading]');
      if (heading) heading.textContent = preferences.combine_lists ? 'Movies & Series' : 'Movies';
    } else if (kind === 'social') {
      const query = url.searchParams.get('q')?.trim() || '';
      const section = url.searchParams.get('section');
      const selected = query || section === 'search' ? 'search' : section === 'followers' ? 'followers' : 'following';
      frame.querySelectorAll<HTMLButtonElement>('[data-profile-section-selector] [data-section]').forEach(button => {
        const active = button.dataset.section === selected;
        button.classList.toggle('is-selected', active);
        button.setAttribute('aria-pressed', String(active));
      });
    }
    return frame;
  }
  if (!statistics) {
    // Pending controls are inert; track the surrounding frame so an early
    // mouse hover can still reveal count placeholders without enabling them.
    frame.addEventListener('pointermove', event => {
      if (event.pointerType !== 'mouse') return;
      const heading = frame.querySelector<HTMLElement>('.category-heading')?.getBoundingClientRect();
      const counts = frame.querySelector<HTMLElement>('.status-filters')?.getBoundingClientRect();
      frame.toggleAttribute('data-list-counts-hover', !!heading && !!counts && event.clientX >= counts.left &&
        event.clientX <= counts.right && event.clientY >= heading.top && event.clientY <= counts.bottom);
    });
    frame.addEventListener('pointerleave', () => frame.removeAttribute('data-list-counts-hover'));
  }
  if (statistics) {
    const domain = kind === 'stats/games' ? 'game' : 'screen';
    const preferences = mediaDomains(JSON.parse(nav.dataset.mediaDomains || '{}'));
    const section = statisticsSection(domain, url.searchParams.get('section') || 'overview');
    const media = url.searchParams.get('media');
    frame.dataset.domain = domain;
    frame.dataset.section = section;
    frame.dataset.media = media === 'movie' || media === 'series' ? media : 'all';
    frame.querySelector<HTMLElement>('[data-loading-stats-heading]')!.textContent = statisticsSectionLabel(section);
    const gameGroup = frame.querySelector<HTMLElement>('[data-statistics-domain="game"]');
    const screenGroup = frame.querySelector<HTMLElement>('[data-statistics-domain="screen"]');
    if (gameGroup) gameGroup.hidden = domain !== 'game' && !preferences.show_games;
    if (screenGroup) screenGroup.hidden = domain !== 'screen' && !preferences.show_movies_series;
    const group = domain === 'game' ? gameGroup : screenGroup;
    const selected = group?.querySelector<HTMLButtonElement>(`[data-section="${section}"]`);
    selected?.classList.add('is-selected');
    selected?.setAttribute('aria-pressed', 'true');
    return frame;
  }

  const preferences = mediaDomains(JSON.parse(nav.dataset.mediaDomains || '{}'));
  const choices = game ? gameStatuses : statuses;
  const query = profileListQuery(url.searchParams, choices, preferences.default_sort);
  const status = query.get('status') || 'all';
  const combined = kind === 'list';
  const achievements = game && preferences.show_game_achievements;

  const shell = frame.querySelector<HTMLElement>('[data-pending-list-shell]')!;
  if (game) shell.dataset.showAchievements = String(achievements);
  frame.querySelectorAll<HTMLElement>('.entry-head,.entry-row').forEach(row => row.classList.toggle('combined-row', combined));
  frame.querySelectorAll<HTMLElement>('.entry-type,.entry-type-column').forEach(cell => cell.hidden = !combined);
  frame.querySelectorAll<HTMLElement>('.game-list-achievements,.game-achievements-column').forEach(cell => cell.hidden = !achievements);
  frame.querySelectorAll<HTMLButtonElement>('.status-filters [data-status]').forEach(button => {
    const selected = button.dataset.status === status;
    button.setAttribute('aria-pressed', String(selected));
  });
  const knownGroup = choices.find(([value]) => value === status)?.[1];
  if (knownGroup) frame.querySelector('[data-pending-group-heading]')!.textContent = knownGroup;

  frame.querySelector<HTMLInputElement>('[name=q]')!.value = query.get('q') || '';
  const year = query.get('year');
  if (year) frame.querySelector('#pending-year-value')!.textContent = year;
  const genre = query.get('genre');
  if (genre) frame.querySelector('#pending-genre-filter-value')!.textContent = genre;
  for (const [name, id] of [['sort', 'sort'], ['favorites', 'favorite']]) {
    const select = frame.querySelector<HTMLSelectElement>(`select[name="${name}"]`)!;
    select.value = query.get(name) || select.dataset.filterDefault || '';
    frame.querySelector(`#pending-${id}-filter-value`)!.textContent =
      listFilterLabel(select.value, select.dataset.filterDefault || '', select.dataset.filterLabel || '', select.selectedOptions[0]?.textContent, select.dataset.filterShowDefault === 'true');
  }
  return frame;
}
