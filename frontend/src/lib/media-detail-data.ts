import type { EditorTitle } from './editor-store';
import {countryLabel} from './stats-overview-data.ts';
import {formatDate,localToday} from './date-time.ts';

export type MediaKind = 'movie' | 'series' | 'game' | 'book';
export type GameCreditPerformance = {source?:string;position?:number|null;characters:string[];languages:string[];
  attributes?:({text?:string|null}|null)[]|null;voice?:boolean|null;credited_as?:string|null;uncredited?:boolean|null};
export type DetailPerson = {id: number; kind: 'actor' | 'staff' | 'studio' | 'character'; card_key?:string; performances?:{id:number;name:string;image?:string|null;language?:string|null}[]; name: string; image?: string | null; character_image?: string | null; character_images?: string[]; url: string | null; roles: string[]; role_codes?: string[]; position?: number | null; credit_order?:number; episode_count?:number; producer_episode_count?:number; episode_total?:number; characters: string[];languages?:string[];credit_performances?:GameCreditPerformance[];jobs?:string[]};
export function detailCreditText(person:DetailPerson) {
  return person.characters.join(' / ')||(person.jobs?.length?person.jobs.join(' · '):person.roles.join(', '));
}
export function detailCreditDescription(person:DetailPerson) {
  return person.credit_performances?.map(performance=>{
    const attributes=[...new Set((performance.attributes||[]).map(value=>value?.text).filter((value):value is string=>typeof value==='string'&&!!value))];
    if(performance.credited_as&&!attributes.includes(`as ${performance.credited_as}`))attributes.push(`as ${performance.credited_as}`);
    if(performance.uncredited===true&&!attributes.includes('uncredited'))attributes.push('uncredited');
    return [performance.characters.join(' / '),attributes.join(', ')].filter(Boolean).join(' — ');
  }).filter(Boolean).join('\n')||detailCreditText(person);
}
export function gamePreviewCreditTitle(person:DetailPerson) {
  return [person.name,detailCreditDescription(person)].filter(Boolean).join('\n');
}
export function detailCreditEpisodes(person:DetailPerson) {
  const count=person.producer_episode_count,total=person.episode_total;
  if(person.kind!=='staff'||!person.roles.some(role=>/^(executive )?producer$/i.test(role))||
      person.roles.some(role=>/^(creator|showrunner|head writer)$/i.test(role))||
      typeof count!=='number'||!Number.isInteger(count)||count<1||
      (typeof total==='number'&&Number.isInteger(total)&&count>=total))return '';
  return `${count} ${count===1?'episode':'episodes'}`;
}
export function detailCastPresentation(person: DetailPerson, mode: 'actors' | 'characters') {
  const character = person.characters.filter(Boolean).join(' / ');
  return {primary: mode === 'characters' && character ? character : person.name,
    secondary: mode === 'characters' ? character ? person.name : '' : character || person.roles.join(', '),
    images: [...new Set((mode === 'characters' ? [person.character_image, ...(person.character_images || []), person.image] : [person.image]).filter((url):url is string=>!!url))]};
}
export type DetailMedia = EditorTitle & {
  primary?:Record<string,any>;
  primary_status?:import('./detail-background').DetailLoadState;
  id: number; type: MediaKind; overview?: string | null; year?: string; release_date?: string | null;
  release_date_precision?:string|null; release_quarter?:number|null;
  original_title?: string; tagline?: string; release_status?: string; original_language?: string;
  series_airing?: {season_number?:number|null;episode_number?:number|null;air_date?:string|null;air_at?:string|null}|null;
  runtime?: number; episode_runtime?: number; season_count?: number; episode_count?: number;
  budget?: number | null; revenue?: number | null;
  genres: string[]; seasons: any[]; episodes_loaded?:boolean; friends: any[]; friends_average?: number | null;
  people: DetailPerson[]; organizations: DetailPerson[]; posters: string[]; artwork: string[]; relations: any[]; similar: any[]; related_pending?: boolean;
  character_status?: {state:string;pending?:boolean;error?:string|null;retry_after?:number};
  game_characters?:import('./game-cast-data').GameCharacter[];
  game_character_status?:{complete?:boolean;source?:string;pending?:boolean};
  game_credit_status?: {state:string;pending?:boolean;error?:string|null;retry_after?:number;complete?:boolean;coverage?:string};
  completion_estimates?:import('./game-time-to-beat').CompletionEstimates|null;
  game_estimate_status?:import('./detail-background').DetailLoadState;
  game_rating_status?:import('./detail-background').DetailLoadState;
  game_info_status?:import('./detail-background').DetailLoadState;
  game_offer_context?:Omit<import('./game-offer-data').GameOffers,'offers'>;
  game_ratings?:import('./game-ratings-data').GameRatings|null;
  game_metadata_status?:{primary_ready:boolean;primary_revision?:string|null;state:string;pending?:boolean;error?:string|null;retry_after?:number};
  game_newer_editions?:{editions:{id:number;title:string;year:number;poster?:string|null}[];status:{state:string}};
  game_achievement_catalogue?:import('./game-achievement-catalogue').AchievementCatalogueResponse;
  game_info?:import('./game-info-data').GameInfo|null;
  image_status?: {state:string;error?:string|null;retry_after?:number};
  background_status?: {state:string;error?:string|null;retry_after?:number};
  backdrop_fallback?:string;
  backdrop_mobile?:string;
  backdrop_fallbacks?:string[];
  preview_status?:{state:string;retry_after?:number};
  artwork_preview?:{image?:string|null;thumbnail?:string|null};
  artwork_thumbnails?:Record<string,string>;
  scores_pending?: boolean;
  credits_pending?: boolean;
  credits_extension_pending?: boolean;
  sources: {name: string; url: string}[]; editions: any[]; releases: any[]; prices: any[];
  platforms?:string[];
  countries: string[]; pages?: number; creators?: {name: string}[]; networks?: {name: string}[];
  tmdb_score?: number | null; imdb_score?: number | null; rt_critic_score?: number | null; rt_audience_score?: number | null;
  imdb_id?: string; tvdb_id?: number; tracking_available?: boolean;
  has_game_children?:boolean;
  base_game?:{id:number;title:string;image_url?:string|null}|null;
};
export const kindLabel = {movie:'Movie', series:'Series', game:'Game', book:'Book'};
// Browse's canonical movie/series genre IDs; provider-specific names stay local.
const browseGenres: Record<string, number> = {
  Action:28, Adventure:12, Animation:16, Comedy:35, Crime:80, Documentary:99,
  Drama:18, Family:10751, Fantasy:14, History:36, Horror:27, Music:10402,
  Mystery:9648, Romance:10749, 'Science Fiction':878, 'TV Movie':10770,
  Thriller:53, War:10752, Western:37, 'Action & Adventure':10759, Kids:10762,
  News:10763, Reality:10764, 'Sci-Fi & Fantasy':10765, Soap:10766, Talk:10767,
  'War & Politics':10768,
};
const seriesGenreIds = new Set([16,35,80,99,18,10751,9648,37,10759,10762,10763,10764,10765,10766,10767,10768]);
const sharedGenreIds = new Set([16,35,80,99,18,10751,9648,37]);
export function detailBrowseHref(type: MediaKind, options: {year?: string; genre?: string} = {}) {
  if (type !== 'movie' && type !== 'series') return null;
  const params = new URLSearchParams({type});
  if (options.year && /^\d{4}$/.test(options.year)) {
    params.set('start', `${options.year}-01-01`);
    params.set('end', `${options.year}-12-31`);
    params.set('view', 'timeline');
  }
  if (options.genre) {
    const id=browseGenres[options.genre];
    const canonical=id && (type==='series' ? seriesGenreIds.has(id) : !seriesGenreIds.has(id)||sharedGenreIds.has(id));
    params.set('genres', canonical ? String(id) : `name:${options.genre}`);
  }
  return `/browse?${params}`;
}
export function detailCreators(people: DetailPerson[]) {
  return people.filter(person => person.kind !== 'actor' && person.roles.some(role => /^(director|supervising director|creator|showrunner|head writer|author|developer)$/i.test(role.trim()))).slice(0,2);
}
export function detailWorkCaption(work: {type?: MediaKind; genres?: string[]; year?: string}, similar = false) {
  return [similar ? work.genres?.find(genre => typeof genre === 'string' && genre.trim())?.trim() : work.type ? kindLabel[work.type] : null, work.year].filter(Boolean).join(' · ');
}
const nameKey=(name:string)=>name.trim().toLocaleLowerCase().replace(/\s+/g,' ');
const roleText=(person:DetailPerson)=>[...person.roles,...(person.role_codes||[])].join(' ');
export function detailCredits(media:DetailMedia) {
  const position=(person:DetailPerson)=>person.credit_order??person.position??Number.MAX_SAFE_INTEGER;
  const screen=media.type==='movie'||media.type==='series';
  const cast=media.people.filter(person=>person.kind==='actor').sort((a,b)=>position(a)-position(b)).slice(0,screen?(media.type==='movie'?16:24):undefined);
  const priority=(person:DetailPerson)=>{
    const roles=media.type==='game'?[...person.roles,...(person.role_codes||[]),
      ...(person.jobs||[]).map(job=>job.split(':',1)[0].trim())]:person.roles.length?person.roles:person.role_codes||[];
    const ranks=[/^(director|supervising director|creator|showrunner|head writer)$/i,/^(writer|screenplay|screenwriter|teleplay|story|author|novel|book|play|original story|characters|characters created by)$/i,/^(cinematographer|cinematography|director of photography|composer|original music composer|editor|film editor|production design|production designer|costume design|costume designer|casting|casting director|visual effects supervisor|animation director)$/i,/^(producer|developer)$/i,...(media.type==='series'?[/^executive producer$/i]:[])];
    const rank=ranks.findIndex(pattern=>roles.some(role=>pattern.test(role.trim())));
    return rank<0?99:rank;
  };
  const crew=media.people.filter(person=>person.kind!=='actor').sort((a,b)=>priority(a)-priority(b)||position(a)-position(b));
  const companies=new Map<string,DetailPerson>();
  for(const person of media.organizations.filter(person=>/producer|production|studio|developer|publisher/i.test(roleText(person)))){
    const key=String(person.id),previous=companies.get(key);
    companies.set(key,previous?{...previous,url:previous.url||person.url,image:previous.image||person.image,
      roles:[...new Set([...previous.roles,...person.roles])],role_codes:[...new Set([...(previous.role_codes||[]),...(person.role_codes||[])])]}:person);
  }
  const studios=[...companies.values()];
  const principal=screen?crew.filter(person=>priority(person)<99).slice(0,16):crew;
  return {cast,principal,supporting:[],studios,
    preview:cast.length?cast.slice(0,8):principal.slice(0,8)};
}
export function detailOrganizationFacts(media:DetailMedia) {
  const groups:{label:string;rows:{name:string;url?:string|null}[]}[]=[];
  const seen=new Set<string>();
  const add=(label:string,rows:{name:string;url?:string|null}[])=>{
    const unique=rows.filter(row=>{const key=nameKey(row.name);if(!key||seen.has(key))return false;seen.add(key);return true;});
    if(unique.length)groups.push({label,rows:unique});
  };
  add('Created by',media.creators||[]);
  // The title's primary TMDB networks take precedence over alternate regional
  // broadcasters/distributors from catalogue enrichment (e.g. YouTube rentals).
  const networks=media.organizations.filter(person=>/broadcaster|network/i.test(roleText(person)));
  add('Network',media.networks?.length?media.networks.map(network=>({name:network.name,url:networks.find(row=>nameKey(row.name)===nameKey(network.name))?.url})):networks);
  const production=detailCredits(media).studios;
  if(media.type==='book')add('Publisher',production);
  else if(media.type==='game'){
    add('Developer',production.filter(person=>/developer/i.test(roleText(person))));
    add('Publisher',production.filter(person=>/publisher/i.test(roleText(person))));
  }else add('Studios',production);
  return groups;
}

export function gameCrewPreview(people: DetailPerson[]) {
  const roles = (person: DetailPerson) => [
    ...person.roles, ...(person.role_codes || []), ...(person.jobs || []).map(job => job.split(':', 1)[0]),
  ].map(role => role.trim().replace(/[_-]/g, ' '));
  const music = /^(?:(?:lead|original(?: music)?) )?composer$|^(?:music director|director of music)$/i;
  const keyRole = /^(?:(?:game|creative|art|design|technical|animation|narrative) director|director|(?:original )?creator|(?:lead )?(?:game )?designer|(?:lead |narrative )?writer|(?:executive |lead )?producer)$/i;
  const credited = people.map(person => ({person, roles:roles(person)}));
  const musicCredit = credited.find(row => row.roles.some(role => /^(?:music director|director of music)$/i.test(role)))
    ?? credited.find(row => row.roles.some(role => music.test(role)));
  const candidates = credited.filter(row => row !== musicCredit && !row.roles.some(role => music.test(role))
    && row.roles.some(role => keyRole.test(role)));
  const lead = candidates.find(row => row.roles.some(role => /^(?:(?:game|creative) )?director$/i.test(role)));
  const ordered = lead ? [lead, ...candidates.filter(row => row !== lead)] : candidates;
  const core = ordered.slice(0, musicCredit ? 3 : 4);
  if (musicCredit) core.splice(1, 0, musicCredit);
  return core.map(row => row.person);
}

export function gameStudioPreview(studios: DetailPerson[]) {
  const developer = studios.find(studio=>/developer/i.test(roleText(studio)));
  const publisher = studios.find(studio=>/publisher/i.test(roleText(studio)));
  return [...new Set([developer, publisher, ...studios].filter((studio):studio is DetailPerson=>!!studio))].slice(0,4);
}

export function gameMobilePlatforms(media: Pick<DetailMedia, 'platforms' | 'releases'>) {
  const platforms = [...(media.platforms || []), ...media.releases.map(release => release.platform)];
  const shortName = (value: string) => value.trim().replace(/^(?:playstation|ps)\s*([1-5])$/i, 'PS$1')
    .replace(/^xbox series x\s*(?:\||\/)\s*s$/i, 'Series X|S')
    .replace(/^nintendo switch$/i, 'Switch');
  return [...new Map(platforms.filter((value): value is string => typeof value === 'string' && !!value.trim())
    .map(value => { const name = shortName(value); return [name.toLowerCase(),name]; })).values()];
}
export type DetailInformationRow={label:string;value?:string;date?:string;items?:{name:string;url?:string|null}[];pending?:boolean;
  airing?:{position:string;dateTime:string}};
export type MobileFactGroup = 'airing' | 'glance' | 'more';

export function mobileFactRows(rows: DetailInformationRow[], group: MobileFactGroup, kind: MediaKind) {
  const priorities = kind === 'series' ? ['Status', 'Seasons', 'Episode runtime'] : ['Releases', 'Released', 'Runtime'];
  if (group === 'airing') return rows.filter(row => row.airing);
  if (group === 'glance') return priorities.flatMap(label => rows.filter(row => row.label === label && !row.airing));
  const datedMovie = kind === 'movie' && rows.some(row => row.label === 'Released' && (row.date || row.value));
  return rows.filter(row => !row.airing && !priorities.includes(row.label)
    && !(datedMovie && row.label === 'Status' && row.value === 'Released'));
}

/** Shared SSR/live order; absence becomes a skeleton only while acquisition is pending. */
export function detailInformationRows(media:DetailMedia,pending=false,facts=detailFacts(media)):DetailInformationRow[] {
  const values=new Map<string,DetailInformationRow>(facts.map(row=>[row.label,row]));
  if (media.type === 'series' && (media.series_airing || media.release_status?.trim().toLowerCase() === 'airing')) {
    const {season_number:season,episode_number:episode,air_at,air_date}=media.series_airing||{};
    const position=typeof season==='number'&&Number.isInteger(season)&&season>0
      &&typeof episode==='number'&&Number.isInteger(episode)&&episode>0?`S${season}E${episode}`:'';
    values.set('Status',{label:'Status',value:'Airing',airing:{position,dateTime:air_at||air_date||''}});
  }
  for(const group of detailOrganizationFacts(media))values.set(group.label,{label:group.label,items:group.rows});
  const release=values.has('Releases')?'Releases':'Released';
  // Keep the row signature independent of where the date is formatted.
  if(media.release_date && values.has(release))values.set(release,{label:release,date:media.release_date.slice(0,10)});
  const order=[release,'Status',...(media.type==='series'?['Episode runtime','Seasons','Episodes','Created by','Network']:['Runtime']),
    'Language','Country',...(media.type==='movie'?['Budget','Box office']:[]),'Studios'];
  return order.flatMap(label=>values.has(label)?[values.get(label)!]:pending?[{label,pending:true}]:[]);
}
export function localMediaId(value: string | undefined) {
  return /^[1-9][0-9]{0,9}$/.test(value || '') && Number(value) <= 2147483647 ? Number(value) : null;
}
export function prepareDetail(raw: Record<string, any>): DetailMedia {
  const detail: Record<string, any> = {...raw, entry:raw.entry || null};
  for (const field of ['genres','seasons','friends','people','organizations','posters','artwork','relations','similar','sources','editions','releases','prices','countries']) {
    detail[field] = Array.isArray(raw[field]) ? raw[field] : [];
  }
  detail.similar=detail.similar.filter((work:any)=>work.type===raw.type);
  return detail as DetailMedia;
}
export function durationLabel(minutes?: number | null) {
  if (!minutes || minutes < 0) return '';
  const hours = Math.floor(minutes / 60), rest = Math.round(minutes % 60);
  return hours ? `${hours}h${rest ? ` ${rest}m` : ''}` : `${rest}m`;
}
export function detailDate(value?: string | null, quarter?:number|null) {
  if(value&&/^\d{4}$/.test(value)&&typeof quarter==='number'&&Number.isInteger(quarter)&&quarter>=1&&quarter<=4)return `Q${quarter} ${value}`;
  return formatDate(value?.slice(0, 10));
}
export function detailSynopsis(value?: string | null, oneParagraph=false) {
  const full=(value||'').trim();
  if(oneParagraph){
    const end=full.search(/\r?\n\s*\r?\n/);
    return {lead:end<0?full:full.slice(0,end),rest:end<0?'':full.slice(end),shortened:false,expandable:end>=0};
  }
  const words=[...full.matchAll(/\S+/g)];
  const shortened=words.length>120;
  const end=shortened?words[119].index!+words[119][0].length:full.length;
  const lead=full.slice(0,end),rest=full.slice(end);
  return {lead,rest,shortened,expandable:shortened};
}
export function progressTotal(media: DetailMedia) {
  if (media.type === 'movie') return 1;
  const seasons = media.seasons.filter(season => season.season_number > 0);
  return seasons.some(season => season.released_count != null)
    ? seasons.reduce((sum, season) => sum + Number(season.released_count || 0), 0) : media.episode_count || null;
}
export function detailFacts(media: DetailMedia, today = localToday()) {
  const facts: {label: string; value: string}[] = [];
  const add = (label: string, value: unknown) => { if (value != null && value !== '' && value !== 0) facts.push({label,value:String(value)}); };
  const release = (media.release_date || media.year || '').slice(0,10);
  const future = /^\d{4}(?:-\d{2}){0,2}$/.test(release) && release > today.slice(0,release.length);
  add(media.type === 'book' ? 'First published' : future ? 'Releases' : 'Released', detailDate(media.release_date,
    media.type==='game'&&media.release_date_precision==='quarter'?media.release_quarter:null) || media.year);
  add('Status',media.release_status);
  if (media.type === 'movie') add('Runtime',durationLabel(media.runtime));
  if (media.type === 'series') {
    add('Episode runtime',durationLabel(media.episode_runtime)); add('Seasons',media.season_count); add('Episodes',media.episode_count);
  }
  add('Language',media.original_language?.toUpperCase());
  add('Country',media.countries.map(countryLabel).join(', '));
  if (media.type === 'movie') {
    const dollars = new Intl.NumberFormat('en', {style:'currency',currency:'USD',maximumFractionDigits:0});
    for (const [label, value] of [['Budget', media.budget], ['Box office', media.revenue]] as const) {
      if (typeof value === 'number' && Number.isSafeInteger(value) && value > 0) add(label, dollars.format(value));
    }
  }
  if (media.type === 'book') add('Pages',media.pages);
  if (media.type === 'game') add('Platforms',[...new Set([...(media.platforms||[]),...media.releases.map(release => release.platform)].filter(Boolean))].join(', '));
  return facts;
}
export function relationLabel(relation: string, reverse = false) {
  const labels: Record<string, [string,string]> = {dlc:['DLC for','DLC'],expansion:['Expansion of','Expansion'],
    standalone_expansion:['Expansion of','Standalone expansion'],remake:['Remake of','Remake'],remaster:['Remaster of','Remaster'],
    port:['Port of','Port'],version:['Version of','Version'],series_member:['Series','Series'],recommendation:['Related','Related'],
    adaptation:['Adaptation of','Adaptation'],based_on:['Source','Adaptation'],prequel:['Prequel to','Sequel'],sequel:['Sequel to','Prequel'],spin_off:['Spin-off of','Spin-off'],shared_universe:['Shared universe','Shared universe']};
  return labels[relation]?.[reverse ? 1 : 0] || 'Related';
}
export function moneyLabel(value: {currency?: string; amount?: number; amountInt?: number} | null | undefined) {
  if (!value?.currency || !/^[A-Z]{3}$/.test(value.currency)) return null;
  try {
    const format = new Intl.NumberFormat('en', {style:'currency',currency:value.currency});
    const digits = format.resolvedOptions().maximumFractionDigits ?? 2;
    const amount = typeof value.amount === 'number' ? value.amount : typeof value.amountInt === 'number' ? value.amountInt / 10 ** digits : NaN;
    return Number.isFinite(amount) && amount >= 0 ? format.format(amount) : null;
  } catch { return null; }
}
