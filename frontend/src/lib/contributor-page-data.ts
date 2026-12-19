import type { BrowseItem } from './browse-card-actions';
import {browseCardHref} from './browse-card-data.ts';

export interface ContributorWork extends BrowseItem {
  entry: Record<string, any> | null;
  key: string; href: string | null; release_date: string | null; roles: string[]; characters: string[];
  characters_pending?:boolean;
  has_episode_credits?: boolean;
  category_ids?: number[];
  credit_sources?:{kind:string;title:string}[];
  appearance?:{label:string;poster?:string;seasons:AppearanceSeason[]};
}
export function hasEpisodeCredits(work: Pick<ContributorWork, 'type'|'tmdb_id'|'has_episode_credits'>) {
  return work.type === 'series' && !!work.tmdb_id && work.has_episode_credits === true;
}

interface AppearanceSeason {label:string;year:string;roles:string[]}

export function contributorWorkTitle(work: Pick<ContributorWork, 'title'|'appearance'>) {
  return work.appearance ? `${work.title} – ${work.appearance.label}` : work.title;
}

export function appearanceSeasonText(season: AppearanceSeason) {
  return `${season.label}${season.year ? ` (${season.year})` : ''}${season.roles.length ? ` – ${season.roles.join(' / ')}` : ''}`;
}
export function contributorCreditScope(work: Pick<ContributorWork,'title'|'credit_sources'>) {
  const sources=work.credit_sources||[];
  const labels:Record<string,string>={dlc:'DLC',expansion:'Expansion',update:'Update',episode:'Episode',edition:'Edition',port:'Port'};
  return sources.map(source=>{
    if(source.kind==='episode'){
      const episode=/^(.+?):\s*(Episode\s+.+)$/i.exec(source.title);
      if(episode&&(work.title===episode[1]||work.title.startsWith(episode[1]+':')))return episode[2];
    }
    const title=source.title.startsWith(work.title+':')?source.title.slice(work.title.length+1).trim():source.title;
    return `${labels[source.kind]||source.kind}: ${title}`;
  }).join(' · ');
}
export interface ContributorPage {
  kind: 'actor' | 'staff' | 'studio'; key: string; name: string; image: string | null; description: string | null;
  banner?: string | null;
  birthday: string | null; deathday: string | null; place_of_birth: string | null; department: string | null;
  aliases: string[]; countries: string[]; headquarters: string | null; links: {label:string;href:string}[];
  roles: string[]; works: ContributorWork[]; known_works: number; list_count: number | null;
  membership_work_ids?: number[];
  role_options?: ('actor' | 'staff')[]; primary_label?: string;
  tab_roles?:import('./contributor-availability').PersonTabRoles;
  tab_domains?:import('./contributor-availability').Domains;
  tab_availability_current?:boolean;
  tab_availability_retry_after?:number;
  total: number | null; page: number; has_more: boolean; next_cursor: string | null; source: 'local' | 'provider'; notice: string | null;
  game_person_status?:import('./contributor-source-refresh').GamePersonStatus|null;
  game_company_status?:import('./contributor-source-refresh').GamePersonStatus|null;
  category_exclusions?: number[];
}

export function filterContributorCategories(page: ContributorPage): ContributorPage {
  if (!page.category_exclusions?.length) return page;
  const excluded = new Set(page.category_exclusions);
  return {...page, works: page.works.filter(work => !work.category_ids?.some(id => excluded.has(id)))};
}

export function matchesScreenSelection(work: ContributorWork, query: URLSearchParams) {
  const media = query.get('media_type');
  return (!media || media === 'all' || media === work.type) &&
    (query.get('list_scope') !== 'in' || !!work.list_status);
}

export function projectCompleteScreenSelection(page: ContributorPage, query: URLSearchParams) {
  if (page.source !== 'local' || page.notice || page.page !== 1 ||
      page.works.some(work => work.type === 'game')) return undefined;
  const complete = !page.has_more && page.total === page.works.length;
  const listed = query.get('list_scope') === 'in' && page.list_count !== null &&
    page.works.filter(work => work.list_status).length === page.list_count;
  if (!complete && !listed) return undefined;
  const works = page.works.filter(work => matchesScreenSelection(work, query));
  return {...page, works, total: works.length, has_more: false, next_cursor: null};
}

export function contributorParams(search: URLSearchParams, signedIn: boolean) {
  const params = new URLSearchParams();
  const type = search.get('media_type');
  if (search.get('domain') === 'game' || search.get('domain') !== 'movies-series' && type === 'game') params.set('media_type', 'game');
  else if (type === 'all' || type === 'movie' || type === 'series') params.set('media_type', type);
  const list = search.get('list_scope');
  if (signedIn && list === 'in') params.set('list_scope', list);
  const role = search.get('role');
  if (role === 'actor' || role === 'staff') params.set('role', role);
  const page = Number(search.get('page'));
  if (Number.isInteger(page) && page > 1 && page <= 500) params.set('page', String(page));
  if (search.get('cursor')) params.set('cursor', search.get('cursor')!.slice(0,400));
  if (search.get('source') === 'local' || search.get('source') === 'provider') params.set('source', search.get('source')!);
  return params;
}
export function initialContributorParams(search: URLSearchParams, signedIn: boolean, kind: 'person' | 'actor' | 'studio') {
  const params = contributorParams(search, signedIn);
  if (search.get('domain') === 'movies-series' && !params.has('media_type')) params.set('media_type', 'all');
  if (kind === 'actor' && !params.has('role')) params.set('role', 'actor');
  if (kind === 'studio') params.delete('role');
  return params;
}
export function contributorRequestPath(endpoint: string, query: URLSearchParams, categoryCandidates = false) {
  const params = new URLSearchParams(query);
  params.set('media_type', params.get('media_type') || 'all');
  if (categoryCandidates && params.get('media_type') !== 'game') params.set('category_candidates', 'true');
  params.sort();
  return `/api/proxy/tracking/${endpoint}?${params}`;
}
export function contributorYear(work: Pick<ContributorWork, 'release_date' | 'year'>) {
  const year = (work.release_date || work.year || '').slice(0,4);
  return /^[0-9]{4}$/.test(year) ? year : 'Undated';
}
export function contributorMediaLabel(type: string) {
  return ({movie:'Movie',series:'Series',game:'Game',book:'Book'} as Record<string,string>)[type] || '';
}
export function workHref(work: BrowseItem & {href?:string|null}) {
  if (work.type === 'game') return browseCardHref({...work,href:work.href||undefined}) || null;
  return work.id ? `/title/${work.id}` : work.tmdb_id ? `/discover-title?type=${work.type}&id=${work.tmdb_id}` : work.href || null;
}

export function biographyPreview(value: string | null | undefined, limit = 60) {
  const full = (value || '').trim();
  const first = full.split(/[\r\n]+/)[0] || '';
  const words = first.split(/\s+/).filter(Boolean);
  const shortened = words.length > limit;
  const preview = words.slice(0, limit).join(' ') + (shortened ? '…' : '');
  const boundary = shortened ? [...first.matchAll(/\S+/g)][limit - 1] : null;
  const end = boundary ? boundary.index! + boundary[0].length : first.length;
  const lead = full.slice(0, end), rest = full.slice(end);
  return {preview, full, lead, rest, shortened, expandable:rest.trim().length > 0};
}
