import {formatDateTime,localToday} from './date-time.ts';
export const gameBrowseCategories=[['trending','Trending'],['most_played','Most Played'],['sellers','Top sellers'],['newest','Newest'],['popular','All-time popular'],['score','Highest rated']] as const;
const filters=['q','genres','platforms','start','end','min_metacritic','min_igdb_score','status'];
export const gameBrowseStatus = (status: string | null, timeline: boolean) =>
  status === 'upcoming' || status === 'released' ? status : timeline ? 'released' : '';

export function gameBrowseValues(input:URLSearchParams){
  const values=new URLSearchParams();
  for(const key of filters){const value=(input.get(key)||'').trim();if(value&&value!=='0')values.set(key,value);}
  const timeline = input.get('view') === 'timeline';
  const status = gameBrowseStatus(values.get('status'), timeline);
  if (status) values.set('status', status); else values.delete('status');
  const sort=input.get('sort')||input.get('category')||'all';
  if(gameBrowseCategories.some(([key])=>key===sort))values.set('sort',sort);
  if(timeline){
    values.set('sort','newest');values.set('view','timeline');
  }
  if(gameBrowseCategory(values)!=='trending'){values.delete('min_metacritic');values.delete('min_igdb_score');}
  if(!values.has('q')&&input.get('unfiltered')==='true')values.set('unfiltered','true');
  return values;
}
export function gameBrowseIsCategories(values:URLSearchParams){
  return !values.has('sort')&&!values.has('view')&&!values.has('unfiltered')&&!gameBrowseHasFilters(values);
}
const isDefaultTimelineStatus = (values: URLSearchParams) =>
  values.get('view') === 'timeline' && values.get('status') === 'released';
export const gameBrowseHasFilters=(values:URLSearchParams)=>filters.some(key=>
  !!values.get(key)&&values.get(key)!=='0'&&(key!=='status'||!isDefaultTimelineStatus(values)));
export const gameBrowseCategory=(values:URLSearchParams)=>values.get('sort') || (values.has('status') ? 'newest' : 'trending');
/** A mounted window needs every card's data plus the latest continuation. */
export function gameBrowseSnapshot(state:{loading:boolean;failed:boolean;categories:boolean;values:string;activeValues:string;sections:unknown[];payload:Record<string,any>;rows:unknown[]}){
  if(state.loading||state.failed||state.values!==state.activeValues||state.payload.verification_pending||state.payload.verification_error)return null;
  return {values:state.values,categories:state.categories,sections:state.sections,
    payload:{...state.payload,results:state.categories?state.payload.results:state.rows}};
}
export function gameBrowseRequest(values:URLSearchParams,limit=24,cursor?:string|null,today=localToday()){
  const params=new URLSearchParams(values);params.delete('view');params.delete('sort');
  const timeline=values.get('view')==='timeline';
  // The API already filters non-upcoming timelines to released games.
  if(isDefaultTimelineStatus(values))params.delete('status');
  if(timeline)params.set('timeline','true');
  if(timeline||values.has('status'))params.set('today',today);
  params.set('category',gameBrowseCategory(values));params.set('limit',String(limit));
  if(cursor)params.set('cursor',cursor);
  return `games/browse?${params}`;
}
export function gameBrowseHref(values:URLSearchParams,changes:Record<string,string|null>={}){
  const result=new URLSearchParams(values);for(const [key,value] of Object.entries(changes)){if(value)result.set(key,value);else result.delete(key);}
  const next=gameBrowseValues(result);return `/browse/games${next.size?'?'+next:''}`;
}
export type GamePlatformGroup={id:string;name:string;devices:{id:string;name:string}[]};
export function gamePlatformSelection(values:string[],groups:GamePlatformGroup[]){
  return groups.flatMap(group=>{const devices=group.devices.filter(device=>values.includes(device.id));return devices.length?devices:values.includes(group.id)?[{id:group.id,name:group.name}]:[];});
}
export function gameSourceContext(page:{source?:string|null;source_at?:number|null;fetched_at?:string|null;partial?:boolean;stale?:boolean;coverage_limited?:boolean}){
  return [page.source,page.source_at?formatDateTime(page.source_at*1000,'datetime'):page.fetched_at?formatDateTime(page.fetched_at,'datetime'):null,page.stale?'Cached ranking':null,page.partial?'Partial source coverage':null,page.coverage_limited?'Source scan limit reached':null].filter(Boolean).join(' · ');
}
