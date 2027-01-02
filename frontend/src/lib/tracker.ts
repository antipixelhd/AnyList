import { responsiveArtwork,type ArtworkRoute } from "./responsive-artwork";
import { formatDateTime, timestamp } from './date-time';

export class TrackerRequestError extends Error {
  readonly status:number;
  constructor(status:number) {
    super(status===403?'This profile is private.':status===404?'Not found.':'Unable to load this page. Please try again.');
    this.name='TrackerRequestError';this.status=status;
  }
}

/** Profile pages preserve access failures without treating upstream outages as content. */
export function trackerFailure(cause:unknown) {
  return {message:cause instanceof Error?cause.message:'Unable to load this page. Please try again.',
    status:cause instanceof TrackerRequestError&&[401,403,404].includes(cause.status)?cause.status:503};
}

function readSidecarBase(): string | null {
  if (process.env.READ_SIDECAR_URL) return process.env.READ_SIDECAR_URL.replace(/\/+$/, '');
  if (process.env.RUST_READ_SIDECAR === '1') {
    const port = process.env.RUST_READ_PORT || (process.env.PREVIEW_SLOT === 'beta' ? '8201' : '8200');
    return `http://127.0.0.1:${port}`;
  }
  return null;
}

export async function tracker(path: string, token?: string, deferCold = false) {
  const port = process.env.BACKEND_PORT ?? '7331';
  const headers: Record<string, string> = token ? {Authorization: `Bearer ${token}`} : {};
  const sidecar = readSidecarBase();
  let response: Response;
  if (sidecar) {
    try {
      response = await fetch(`${sidecar}/api/proxy/tracking/${path}`, { headers });
    } catch {
      response = await fetch(`http://127.0.0.1:${port}/tracking/${path}`, { headers });
    }
  } else {
    response = await fetch(`http://127.0.0.1:${port}/tracking/${path}`, { headers });
  }
  if (!response.ok || (deferCold && response.status === 202)) throw new TrackerRequestError(response.status);
  return response.json();
}

export {statuses} from './tracking-statuses.ts';
import {statuses} from './tracking-statuses.ts';

export function artwork(path: string | null, size = 'w342',route:ArtworkRoute='auto') {
  if (!path) return '';
  const image = responsiveArtwork(path, { size, route });
  if (!image) return '';
  if(image.src.startsWith('/api/proxy/media/image/'))return image.src;
  try {
    const url = new URL(image.src);
    return url.protocol === 'https:' ? url.href : '';
  } catch { return ''; }
}

export const scoreLabel = (value: number | null) => value == null || value === 0 ? '—' : Number(value.toFixed(1)).toString();

export const trackedWorkHref=(work:{id:number;type:string})=>`/${work.type==='game'?'games':'title'}/${work.id}`;

export const compactListProgress = (entry: {type?: string; progress: number; released_episodes?: number | null}) =>
  `Progress ${entry.progress}/${entry.type === 'movie' ? 1 : entry.released_episodes ?? '?'}`;

function firstRating(details: any) {
  // Earlier activity payloads did not distinguish a first rating from an edit.
  return details.rating_first === true || (details.rating_first == null && details.previous_score == null);
}

export function activityRating(activity: any) {
  const details = activity.payload || {};
  if (!(details.rating_changed||details.rating_snapshot) || typeof activity.score !== 'number' || activity.score <= 0) return null;
  const previous = typeof details.previous_score === 'number' ? details.previous_score : null;
  const current = typeof activity.score === 'number' ? activity.score : null;
  const seasons = Object.entries(details.season_ratings || {}).map(([number, score]) =>
    ({number: Number(number), score: Number(score)})).filter(row => row.number > 0 && row.score > 0).sort((a,b)=>a.number-b.number);
  const breakdown: {label: string; score: number}[] = [];
  if (activity.media?.type === 'series') {
    const ratings = activity.rating_breakdown;
    if (ratings?.series_score > 0) breakdown.push({label: 'Series rating', score: ratings.series_score});
    for (const [number, score] of Object.entries(ratings?.season_scores || {}).sort(([a], [b]) => Number(a) - Number(b))) {
      if (Number(number) > 0 && typeof score === 'number' && score > 0) breakdown.push({label: activitySeasonLabel(details,number), score});
    }
    // A historical card can outlive its list entry or come from an older feed.
    if (!breakdown.length) {
      if (seasons.length) breakdown.push(...seasons.map(({number, score}) => ({label: activitySeasonLabel(details,number), score})));
      else if (details.season_number > 0 && (details.rating_snapshot || details.season_rating_group))
        breakdown.push({label: activitySeasonLabel(details,details.season_number), score: current});
      else breakdown.push({label: 'Series rating', score: current});
    }
  }
  const label = previous == null
    ? `Rated ${scoreLabel(current)} out of 10`
    : `Rating changed from ${scoreLabel(previous)} to ${scoreLabel(current)} out of 10`;
  return { previous, current, label: seasons.length > 1 ? `Average ${scoreLabel(current)} out of 10. ${seasons.map(row=>`${activitySeasonLabel(details,row.number)}: ${scoreLabel(row.score)}`).join(', ')}` : label,
    seasons, breakdown, breakdownId: breakdown.length && activity.key ? `activity-ratings-${encodeURIComponent(activity.key)}` : undefined };
}

export function seasonRange(numbers:number[]) {
  const sorted=[...new Set(numbers)].sort((a,b)=>a-b), ranges:string[]=[];
  for(let i=0;i<sorted.length;i++){
    const first=sorted[i];let last=first;
    while(sorted[i+1]===last+1)last=sorted[++i];
    ranges.push(first===last?String(first):`${first}–${last}`);
  }
  return ranges.join(', ');
}

function activitySeasonLabel(details:any,number:number|string){
  return details.season_names?.[number] || `Season ${number}`;
}

function activitySeasonList(details:any,numbers:number[],compact=false){
  if(numbers.some(number=>details.season_names?.[number]))
    return new Intl.ListFormat('en').format(numbers.map(number=>activitySeasonLabel(details,number)));
  return `${numbers.length===1?'Season':'Seasons'} ${compact?seasonRange(numbers):numbers.join(' and ')}`;
}

function activityEpisodeLabel(details:any){
  const startPosition=details.position_start || (details.episodes_watched===1?details.position:null);
  const first=/^S(\d+)E(\d+)$/.exec(startPosition);
  const last=/^S(\d+)E(\d+)$/.exec(details.position);
  if(!first||!last)return null;
  const label=`${activitySeasonLabel(details,first[1])} Episode ${first[2]}`;
  if(first[1]===last[1])return first[2]===last[2]?label:`${label}–${last[2]}`;
  return `${label} through ${activitySeasonLabel(details,last[1])} Episode ${last[2]}`;
}

export function activityCompletionSuffix(activity:any){
  if(activity.media?.type!=='game'||!activity.payload?.status_changed)return '';
  const seconds=activity.payload?.completion_seconds ?? activity.payload?.total_seconds;
  const hours=seconds==null?null:new Intl.NumberFormat(undefined,{maximumFractionDigits:1}).format(seconds/3600);
  if(activity.status==='completed')return hours==null?'':` in ${hours} hours`;
  if(activity.status==='played')return ` as Played${hours==null?'':` with ${hours}h`}`;
  return '';
}

export function activityAction(activity: any) {
  const details = activity.payload || {};
  if(activity.media?.type==='game'){
    if(details.status_changed&&activity.status==='played')return 'Marked';
    if(details.status_changed&&activity.status==='completed')return 'Completed';
    if(details.status_changed&&activity.status_label)return activity.status_label;
    if(details.status_changed)return ({planning:'Plans to play',playing:'Started playing',played:'Played',completed:'Completed',paused:'Paused',dropped:'Dropped'} as Record<string,string>)[activity.status]||'Updated';
    if(details.rating_changed)return activity.score==null?'Removed rating for':details.rating_first?'Rated':'Changed rating for';
    return '';
  }
  const finished = details.finished_seasons || [];
  if(activity.media?.type==='series'){
    if(details.series_completed&&finished.length<2)return 'Completed';
    if(details.season_status&&details.status_changed&&details.season_number){
      const verb=({planning:'Plans to watch',watching:details.continued_watching?'Continued watching':'Started watching',paused:'Paused',dropped:'Dropped'} as Record<string,string>)[activity.status];
      if(verb)return `${verb} ${activitySeasonLabel(details,details.season_number)} of`;
    }
    if(details.season_rating_group&&details.rating_changed){
      const seasons=Object.keys(details.season_ratings||{}).map(Number);
      return `${firstRating(details)?'Rated':'Changed rating for'} ${activitySeasonList(details,seasons,true)} of`;
    }
  }
  if (!details.season_completion_id && details.status_changed && ['completed', 'dropped', 'paused', 'planning'].includes(activity.status)) {
    return activity.status === 'planning' ? 'Plans to watch' : statuses.find(([status]) => status === activity.status)?.[1] || 'Updated';
  }
  if (activity.media?.type === 'series' && finished.length) {
    const watched=details.bulk_progress&&activityEpisodeLabel(details);
    return `Completed ${activitySeasonList(details,finished)}${watched?` and watched ${watched}`:''} of`;
  }
  if (activity.media?.type === 'series' && details.episodes_watched) {
    const episode = activityEpisodeLabel(details);
    if (episode) return `Watched ${episode} of`;
    const count = Number(details.episodes_watched);
    const end = Number(details.progress);
    if (Number.isFinite(end) && end > 0) {
      const start = Math.max(1, end - count + 1);
      return count === 1 ? `Watched episode ${end} of` : `Watched episodes ${start}–${end} of`;
    }
    return `Watched ${count === 1 ? 'an episode' : `${count} episodes`} of`;
  }
  if (details.status_changed && activity.status === 'watching' && details.started_watching === true) return 'Started Watching';
  if (details.rating_changed) return firstRating(details) ? 'Rated' : 'Changed Rating for';
  return '';
}

export function activityTime(value: string, now = Date.now()) {
  const date = timestamp(value);
  if (!date) return {datetime: '', label: 'Unknown', exact: ''};
  const normalized = date.toISOString();
  const elapsed = Math.max(0, now - date.getTime());
  const minutes = Math.floor(elapsed / 60_000);
  const hours = Math.floor(elapsed / 3_600_000);
  const days = Math.floor(elapsed / 86_400_000);
  let label = 'Just now';
  if (minutes >= 1 && minutes < 60) label = `${minutes} ${minutes === 1 ? 'minute' : 'minutes'} ago`;
  else if (hours >= 1 && hours < 24) label = `${hours} ${hours === 1 ? 'hour' : 'hours'} ago`;
  else if (days >= 1 && days < 7) label = `${days} ${days === 1 ? 'day' : 'days'} ago`;
  else if (days >= 7 && days < 30) {
    const weeks = Math.floor(days / 7);
    label = `${weeks} ${weeks === 1 ? 'week' : 'weeks'} ago`;
  } else if (days >= 30 && days < 365) {
    const months = Math.floor(days / 30);
    label = `${months} ${months === 1 ? 'month' : 'months'} ago`;
  } else if (days >= 365) {
    const years = Math.floor(days / 365);
    label = `${years} ${years === 1 ? 'year' : 'years'} ago`;
  }
  return {
    datetime: normalized,
    label,
    exact: formatDateTime(normalized, 'datetime'),
  };
}
