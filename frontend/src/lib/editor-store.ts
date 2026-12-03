import { localToday } from './date-time';
import { responsiveArtwork,artworkIdentity,cacheArtworkSource,type ArtworkRoute } from './responsive-artwork';
import { DecodedArtwork } from './decoded-artwork.ts';
import {gameHeroChoice} from './game-hero-choice.ts';
import {detailHeroArtwork} from './detail-artwork.ts';
import type {EditorEpisodeMetadata, SeriesEditorSummary} from './series-editor';

export type WorkSubject = {kind:'game'; catalogue_id:number}
  | {kind:'movie'|'series'; media_id:number; tmdb_id?:number|null};

export type EditorTitle = {
  id: number | null; tmdb_id?: number | null; type: string; title: string;
  subject?: WorkSubject; game_class?:string; base_work_id?:number|null;
  game_state?:Record<string,any>;
  poster?: string | null; backdrop?: string | null;
  backdrop_mobile?:string|null;editor_hero?:string|null;pinned_banner?:string|null;
  backdrop_fallbacks?:string[];background_status?:{state?:string;retry_after?:number};
  entry: Record<string, any> | null;
  favorite?: boolean;
  editor_library?: { available: boolean; desired: boolean };
  overview?:string|null; runtime?:number|null; release_date?:string|null; year?:string;
  original_title?:string|null;tagline?:string|null;detail_creators?:string[];detail_has_backdrop?:boolean;
  game_metadata_status?:{primary_ready?:boolean};primary_status?:{pending?:boolean};
  genres?:string[]; tmdb_score?:number|null; progress_positions?:string[];
  editor_progress?:[number,number,number,number,boolean,string|null][];
  seasons?:import('./season-detail-data').DetailSeason[];episodes_loaded?:boolean;
};
type RecordState = {
  title: EditorTitle; committed: EditorTitle['entry'];
  pending: { patch: Record<string, any> | null }[]; tail: Promise<unknown>;
  importing?: Promise<number>; stale?: boolean;
  posterSrc?: string; backdropSrc?: string;
  displayedHero?:{primary:string|null|undefined;path:string;src:string};
  artworkRead?:Promise<void>;artworkReadSignal?:AbortSignal;artworkRetry?:number;
  libraryCommitted?: EditorTitle['editor_library']; libraryPending: {desired: boolean}[];
  favoriteCommitted: boolean;
};
type Transport = (path: string, options?: RequestInit) => Promise<any>;
export type ArtworkUpdate = {poster?:string;backdrop?:string;backdropSrc?:string;
  primaryBackdrop?:string|null;pinnedBanner?:string|null};

/** One viewer-scoped source for editor reads and ordered optimistic writes. */
export class EditorStore {
  private records = new Map<string, RecordState>();
  private viewer = '';
  private reads = new Map<string, Promise<EditorTitle>>();
  private seriesReads = new Map<string, {signal:AbortSignal; request:Promise<any>}>();
  private seriesCache = new Map<number, {value:SeriesEditorSummary; expires:number}>();
  private episodeCache = new Map<string, EditorEpisodeMetadata>();
  private seriesCacheRevision = 0;
  private artworkListeners=new Set<()=>void>();
  private decodedArtwork=new DecodedArtwork(32,12_000_000,()=>this.artworkListeners.forEach(listener=>listener()));
  private request: Transport;
  private changed: (title: EditorTitle) => void;
  private committed: (title:EditorTitle,patch:Record<string,any>|null) => void;
  constructor(request: Transport, changed: (title: EditorTitle) => void = () => {}, committed:(title:EditorTitle,patch:Record<string,any>|null)=>void = () => {}) {
    this.request = request;
    this.changed = changed;
    this.committed = committed;
  }
  scope(viewer: string) {
    if (this.viewer === viewer) return;
    this.viewer = viewer;
    this.records.clear();
    this.reads.clear();
    this.seriesReads.clear();
    this.seriesCache.clear();
    this.episodeCache.clear();
    this.seriesCacheRevision++;
    this.decodedArtwork.clear();
  }
  private key(title: Pick<EditorTitle, 'id' | 'type' | 'tmdb_id' | 'subject'>) {
    if(title.type==='game') {
      if(title.subject?.kind!=='game'||title.id!==title.subject.catalogue_id||!Number.isSafeInteger(title.id)||!title.id||title.id<=0)
        throw new Error('A typed canonical game identity is required.');
      return `game:${title.subject.catalogue_id}`;
    }
    return title.tmdb_id ? `${title.type}:${title.tmdb_id}` : `${title.type}:media:${title.id}`;
  }
  private record(title: EditorTitle) {
    return this.records.get(this.key(title)) || [...this.records.values()].find(r => title.id && r.title.id === title.id && r.title.type===title.type);
  }
  seed(title: EditorTitle) {
    const existing = this.record(title);
    if(existing?.title===title)return title;
    if(title.type==='game'){
      const pinned_banner=title.pinned_banner===undefined?title.game_state?.pinned_banner:title.pinned_banner;
      const mobile=this.mobileArtwork();
      const backdrop=gameHeroChoice({...title,pinned_banner},this.viewer,mobile);
      const defaultHero=pinned_banner||(mobile?title.backdrop_mobile||title.backdrop:title.backdrop)||undefined;
      title={...title,pinned_banner,backdrop,
        ...((!pinned_banner&&backdrop!==defaultHero&&backdrop!==title.backdrop)?{editor_hero:null}:{})};
    }
    if (existing) {
      if (!existing.pending.length && !existing.libraryPending.length && !existing.importing) {
        if(title.type==='series'&&title.id&&title.entry!==undefined&&
            (title.entry===null ? existing.committed!==null :
              ['updated_at','progress','status','season_scores','start_date','finish_date'].some(key=>
                key in title.entry! && JSON.stringify(title.entry![key])!==JSON.stringify(existing.committed?.[key])))) {
          this.seriesCacheRevision++;
          this.seriesCache.delete(title.id);
        }
        const displayed=existing.displayedHero;
        if(title.type!=='game'&&displayed&&title.backdrop===displayed.primary){
          title={...title,backdrop:displayed.path};
        }else if(title.backdrop&&title.backdrop!==displayed?.path){
          existing.displayedHero=undefined;
        }
        if(existing.title.backdrop&&(existing.title.pinned_banner||null)===(title.pinned_banner||null)
          &&existing.title.background_status?.state==='ready'&&(!title.backdrop||title.background_status?.state==='pending'))
          title={...title,backdrop:existing.title.backdrop,background_status:existing.title.background_status,
            backdrop_fallbacks:existing.title.backdrop_fallbacks};
        if(title.entry&&existing.title.entry){
          // A lightweight detail response may omit list-editor projections.
          // Missing metadata is not an instruction to discard known totals.
          const incoming={...title.entry};
          if(!('released_episodes' in incoming))incoming.released_episodes=existing.title.entry.released_episodes;
          if(incoming.progress===existing.title.entry.progress&&!('season_position' in incoming))
            incoming.season_position=existing.title.entry.season_position;
          title={...title,entry:incoming};
        }
        this.applyArtwork(existing,{poster:title.poster||undefined,backdrop:title.backdrop||undefined});
        if('backdrop' in title&&!title.backdrop){existing.title.backdrop=null;existing.backdropSrc=undefined;}
        Object.assign(existing.title, title);
        existing.committed = title.entry;
        existing.favoriteCommitted = title.favorite ?? !!title.entry?.favorite;
        existing.stale = false;
        existing.libraryCommitted = title.editor_library;
      }
      return existing.title;
    }
    const record: RecordState = {title: {...title}, committed: title.entry, pending: [], tail: Promise.resolve(),
      libraryCommitted:title.editor_library, libraryPending:[], favoriteCommitted:title.favorite ?? !!title.entry?.favorite};
    this.records.set(this.key(title), record);
    return record.title;
  }
  get(title: EditorTitle) { return this.record(title)?.title || this.seed(title); }
  hasPendingWrites(title?:EditorTitle) {
    const records=title?[this.record(title)]:[...this.records.values()];
    return records.some(record=>record&&(record.pending.length||record.libraryPending.length||record.importing));
  }
  hasPendingEntryWrites(title: EditorTitle) { return !!this.record(title)?.pending.length; }
  // Bare ids are the legacy Media adapter. Games always use a typed subject.
  find(id: number) { return [...this.records.values()].find(r => r.title.id === id && r.title.type!=='game' && !r.stale)?.title; }
  findSubject(subject:WorkSubject) {
    return [...this.records.values()].find(r=>(!r.stale||r.pending.length>0)&&r.title.type===subject.kind&&r.title.id===
      (subject.kind==='game'?subject.catalogue_id:subject.media_id))?.title;
  }
  hasPendingSubject(subject:WorkSubject){
    const record=subject.kind==='game'?this.records.get(`game:${subject.catalogue_id}`):[...this.records.values()].find(r=>r.title.type===subject.kind&&r.title.id===subject.media_id);
    return !!record?.pending.length;
  }
  invalidateSubject(subject:WorkSubject){
    const record=subject.kind==='game'?this.records.get(`game:${subject.catalogue_id}`):[...this.records.values()].find(r=>r.title.type===subject.kind&&r.title.id===subject.media_id);
    if(record&&!record.pending.length&&!record.libraryPending.length)record.stale=true;
  }
  async loadSubject(subject:WorkSubject) {
    if(subject.kind!=='game') {
      const title=await this.load(subject.media_id);
      if(title.type!==subject.kind)throw new Error('Title identity changed. Please try again.');
      return title;
    }
    const cached=this.findSubject(subject);
    if(cached)return cached;
    const key=`game:${subject.catalogue_id}`;
    const active=this.reads.get(key);
    if(active)return active;
    const viewer=this.viewer;
    const pending=this.request(`games/works/${subject.catalogue_id}`).then(state=>{
      if(viewer!==this.viewer)throw new Error('Your account changed. Please try again.');
      return this.seed({id:subject.catalogue_id,subject,type:'game',title:state.title,poster:state.image_url,
        backdrop:state.backdrop,backdrop_mobile:state.backdrop_mobile,editor_hero:state.editor_hero,
        pinned_banner:state.pinned_banner,background_status:state.background_status,
        game_class:state.game_class,base_work_id:state.base_work_id,game_state:state,
        favorite:state.favorite,entry:state.listed?state:null});
    });
    this.reads.set(key,pending);
    try{return await pending;}finally{if(this.reads.get(key)===pending)this.reads.delete(key);}
  }
  async load(id: number) {
    const cached = [...this.records.values()].find(r => r.title.id === id && r.title.type!=='game');
    if (cached && !cached.stale) return cached.title;
    const key=`media:${id}`;
    const active = this.reads.get(key);
    if (active) return active;
    const viewer = this.viewer;
    const pending = this.request(`editor/${id}`).then(title => {
      if (viewer !== this.viewer) throw new Error('Your account changed. Please try again.');
      return this.seed(title);
    });
    this.reads.set(key, pending);
    try { return await pending; } finally { if (this.reads.get(key) === pending) this.reads.delete(key); }
  }
  invalidate(id: number) {
    const record = [...this.records.values()].find(r => r.title.id === id && r.title.type!=='game');
    if (record) record.stale = true;
    if(record?.title.type==='series') {this.seriesCacheRevision++;this.seriesCache.delete(id);}
  }
  acceptSeasonRating(id:number, rating:{score:number|null;rating_mode:string;season_scores:Record<string,number|null>;updated_at:string}) {
    this.invalidate(id);
    const record=[...this.records.values()].find(record=>record.title.id===id&&record.title.type==='series');
    if(!record?.committed||record.committed.updated_at>rating.updated_at)return;
    Object.assign(record.committed,rating);
    record.stale=false;
    this.paint(record);
    this.committed(record.title,null);
  }
  acceptSaved(saved: Record<string, any>) {
    const record = saved.subject?.kind==='game'
      ? [...this.records.values()].find(r=>r.title.type==='game'&&r.title.id===saved.subject.catalogue_id)
      : [...this.records.values()].find(r => r.title.id === saved.id && r.title.type!=='game');
    if (!record || record.pending.length) return;
    if (record.title.type==='series') {
      this.seriesCacheRevision++;
      this.seriesCache.delete(saved.id);
    }
    this.seed({...record.title, ...(record.title.type==='game'?{game_state:saved,favorite:saved.favorite}:{}),
      entry:(record.title.type==='game'?saved.listed:saved.status) ? saved : null});
    if(record.title.type==='series')this.rememberSeries(saved.id,saved.series_editor);
    this.changed(record.title);
  }
  queueEpisodeWrite(title: EditorTitle, write:()=>Promise<Record<string,any>|undefined>) {
    const record=this.record(title)!;
    const viewer=this.viewer;
    const task=record.tail.catch(()=>{}).then(async()=>{
      if(viewer!==this.viewer||this.record(title)!==record)return;
      const saved=await write();
      if(!saved||viewer!==this.viewer||this.record(title)!==record)return;
      const {series_editor:summary,...entry}=saved;
      record.committed={...entry,released_episodes:entry.released_episodes??record.committed?.released_episodes};
      this.seriesCacheRevision++;
      this.seriesCache.delete(saved.id);
      this.rememberSeries(saved.id,summary);
      this.paint(record);
      return saved;
    });
    record.tail=task;
    return task;
  }
  async resolveId(title: EditorTitle): Promise<number> {
    const record = this.record(title)!;
    if(title.type==='game') {
      const id=title.subject?.kind==='game'?title.subject.catalogue_id:title.id;
      if(!id||!Number.isSafeInteger(id)||id<=0)throw new Error('A canonical game is required.');
      return id;
    }
    if (record.title.id) return record.title.id;
    if (!record.importing) {
      record.importing = this.request(`catalog/${title.type}/${title.tmdb_id}`, {method:'POST'})
        .then(result => { record.title.id = result.id; if ([...this.records.values()].includes(record)) this.changed(record.title); return result.id; })
        .finally(() => { record.importing = undefined; });
    }
    return record.importing;
  }
  private paint(record: RecordState) {
    let entry = record.committed;
    let favorite = record.favoriteCommitted;
    for (const operation of record.pending) {
      if (operation.patch === null) { entry = null; favorite=false; continue; }
      if ('favorite' in operation.patch) favorite=operation.patch.favorite;
      if (!entry && Object.keys(operation.patch).length===1 && 'favorite' in operation.patch) continue;
      const previous = entry?.status;
      const previousProgress = entry?.progress ?? 0;
      const defaults=record.title.type==='game'
        ? {status:'planning',listed:true,score:null,total_seconds:null,completion_seconds:null,replay_count:null,notes:'',start_date:null,finish_date:null}
        : {status:'planning', progress:0, rating_mode:'manual', manual_score:null,
          season_scores:{}, favorite:false, rewatch_count:0, notes:'', start_date:null, finish_date:null};
      entry = {...(entry || defaults), ...operation.patch};
      const finishIntent=operation.patch.finish_date!=null || operation.patch.series_editor?.seasons?.some(
        (season:{completion_date?:string|null})=>season.completion_date!=null);
      if(record.title.type==='game'&&'achievement_mode' in operation.patch){
        const achievements={...(entry.achievements||record.title.game_state?.achievements||{})};
        const mode=operation.patch.achievement_mode;achievements.mode=mode;
        if(mode==='percentage'){
          achievements.count=null;achievements.percentage=operation.patch.achievement_percentage;
        }else if(mode==='count'){
          achievements.count=operation.patch.achievement_count;
          achievements.percentage=achievements.total>0?achievements.count/achievements.total*100:null;
        }else if(mode==='targeted'){
          const delta=Object.values(operation.patch.unlock_updates||{}).reduce<number>((sum,value)=>sum+(value?1:-1),0);
          achievements.exact_count=Math.max(0,(achievements.exact_count||0)+delta);
          achievements.count=achievements.exact_count;
          achievements.percentage=achievements.total>0?achievements.count/achievements.total*100:null;
        }else if(mode==null){achievements.count=achievements.percentage=null;}
        entry.achievements=achievements;
      }
      if ('status' in operation.patch && record.title.type === 'movie') {
        entry.progress = entry.status === 'completed' ? 1 : entry.status === previous ? previousProgress : 0;
      } else if (entry.status === 'completed' && previous !== 'completed' && record.title.type === 'series'
          && !('progress' in operation.patch)) {
        const seasons = (record.title as EditorTitle & {seasons?: {season_number:number;released_count:number|null}[]}).seasons;
        const regular = seasons?.filter(season => season.season_number > 0);
        const released = entry.released_episodes ?? (regular?.length && regular.every(season => season.released_count != null)
          ? regular.reduce((sum, season) => sum + season.released_count!, 0) : null);
        if (released != null && released > 0) entry.progress = released;
      }
      if(finishIntent && record.title.type==='movie')entry.progress=1;
      if (entry.progress !== previousProgress) {
        // The ordered released catalogue allows exact optimistic positions across seasons.
        entry.season_position = entry.progress > 0 ? record.title.progress_positions?.[entry.progress - 1] ?? null : null;
        if ('progress' in operation.patch && !('status' in operation.patch) && !finishIntent && entry.progress > 0) {
          const released = entry.released_episodes ?? (record.title.type === 'movie' ? 1 : null);
          entry.status = previous === 'completed' ||
            (!operation.patch.series_editor && released != null && released > 0 && entry.progress >= released)
            ? 'completed' : 'watching';
        }
      }
      if ('manual_score' in operation.patch) entry.score = operation.patch.manual_score || null;
      const today = localToday();
      if (entry.status !== previous && (record.title.type==='game'?['playing','played'].includes(entry.status):entry.status==='watching') && !entry.start_date && !('start_date' in operation.patch)
          && !(record.title.type==='series' && operation.patch.series_editor)) entry.start_date = today;
      if (entry.status !== previous && entry.status === 'completed' && !entry.finish_date && !('finish_date' in operation.patch)) entry.finish_date = today;
    }
    if(entry)entry={...entry,favorite};
    record.title.favorite=favorite;
    record.title.entry = entry;
    if ([...this.records.values()].includes(record)) this.changed(record.title);
  }
  cachedSeries(id:number|null) {
    const cached = id == null ? undefined : this.seriesCache.get(id);
    return cached && cached.expires > Date.now() ? cached.value : undefined;
  }
  private rememberSeries(id:number, value:SeriesEditorSummary|undefined) {
    if (!value?.ready) return;
    this.seriesCache.delete(id);
    this.seriesCache.set(id, {value, expires:Date.now() + 15_000});
    if (this.seriesCache.size > 32) this.seriesCache.delete(this.seriesCache.keys().next().value!);
  }
  private readSeriesPath(path:string, signal:AbortSignal) {
    const pending = this.seriesReads.get(path);
    if (pending && !pending.signal.aborted) return pending.request;
    const viewer = this.viewer;
    const request = this.request(path,{signal}).then(value => {
      if (signal.aborted || viewer !== this.viewer) throw new DOMException('Editor closed', 'AbortError');
      return value;
    }).finally(() => {
      if (this.seriesReads.get(path)?.request === request) this.seriesReads.delete(path);
    });
    this.seriesReads.set(path, {signal, request});
    return request;
  }
  async readSeries(id:number, signal:AbortSignal):Promise<SeriesEditorSummary> {
    const revision = this.seriesCacheRevision;
    const value = await this.readSeriesPath(`entry/${id}/series-editor`, signal);
    if (revision === this.seriesCacheRevision) this.rememberSeries(id, value);
    return value;
  }
  async prepareSeries(id:number, signal:AbortSignal):Promise<SeriesEditorSummary> {
    const viewer=this.viewer;
    const record=[...this.records.values()].find(row=>row.title.type==='series'&&row.title.id===id);
    if (record?.pending.length) await record.tail.catch(()=>{});
    if (signal.aborted || viewer!==this.viewer) throw new DOMException('Editor closed','AbortError');
    const cached=this.cachedSeries(id);
    if (cached) return cached;
    const revision=this.seriesCacheRevision;
    const value=await this.readSeries(id,signal);
    if (signal.aborted || viewer!==this.viewer) throw new DOMException('Editor closed','AbortError');
    // A write may finish while the intent-prefetch is in flight.
    if (revision!==this.seriesCacheRevision) return this.prepareSeries(id,signal);
    return value;
  }
  async readSeriesEpisode(id:number, episode:number, signal:AbortSignal):Promise<EditorEpisodeMetadata> {
    const path = `entry/${id}/series-editor/episodes/${episode}`;
    const cached = this.episodeCache.get(path);
    if (cached) return cached;
    const value = await this.readSeriesPath(path, signal);
    this.episodeCache.set(path,value);
    if (this.episodeCache.size > 96) this.episodeCache.delete(this.episodeCache.keys().next().value!);
    return value;
  }
  write(title: EditorTitle, patch: Record<string, any>, optimistic?:Record<string,any>, options?: Pick<RequestInit,'keepalive'>) {
    const viewer = this.viewer;
    const record = this.record(title)!;
    const operation = {patch: {...patch, ...optimistic}};
    if (title.type==='series') {this.seriesCacheRevision++;if(title.id)this.seriesCache.delete(title.id);}
    record.pending.push(operation);
    this.paint(record);
    const task = record.tail.catch(() => {}).then(async () => {
      let succeeded=false;
      try {
        if (viewer !== this.viewer) throw new Error('Your account changed. Please try again.');
        const id = await this.resolveId(record.title);
        if (viewer !== this.viewer) throw new Error('Your account changed. Please try again.');
        const game=record.title.type==='game';
        const favoriteOnly=game&&Object.keys(patch).length===1&&'favorite' in patch;
        const child=game&&['expansion','dlc'].includes(record.title.game_class||'');
        const path=game?(favoriteOnly?`games/favorites/${id}`:`games/${child?'children':'entries'}/${id}${record.title.game_class==='dlc'?'?listed=false':''}`):`entry/${id}`;
        const body=game&&!favoriteOnly?{...patch,revision:record.committed?.revision??record.title.game_state?.revision??null}:patch;
        const payload = JSON.stringify(body);
        const keepalive = options?.keepalive && new TextEncoder().encode(payload).byteLength <= 64 * 1024;
        const saved = await this.request(path, {method:favoriteOnly?'PUT':'PATCH', headers:{'Content-Type':'application/json'}, body:payload, ...(keepalive?{keepalive}:{})});
        const {series_editor:seriesSummary, ...entry} = saved;
        record.committed = (game?saved.listed:saved.status) ? entry : null;
        if(game)record.title.game_state=saved;
        record.favoriteCommitted = saved.favorite ?? record.favoriteCommitted;
        if (!game && record.title.type === 'series') {
          this.seriesCacheRevision++;
          this.seriesCache.delete(id);
          this.rememberSeries(id,seriesSummary);
        }
        record.stale = false;
        succeeded=true;
        return saved;
      } catch(cause) {
        if(record.title.type==='game'&&(cause as any).status===409){
          record.stale=true;
          const base=(cause as any).detail?.base_work_id;
          if(base)for(const other of this.records.values())if(other.title.type==='game'&&other.title.id===base)other.stale=true;
        }
        throw cause;
      } finally {
        record.pending.splice(record.pending.indexOf(operation), 1);
        this.paint(record);
        if(succeeded&&viewer===this.viewer&&[...this.records.values()].includes(record))this.committed(record.title,patch);
      }
    });
    record.tail = task;
    return task;
  }
  remove(title: EditorTitle) {
    const viewer = this.viewer;
    const record = this.record(title)!;
    if (title.type==='series') {this.seriesCacheRevision++;if(title.id)this.seriesCache.delete(title.id);}
    const operation = {patch:null};
    record.pending.push(operation);
    this.paint(record);
    const task = record.tail.catch(() => {}).then(async () => {
      let succeeded=false;
      try {
        if (viewer !== this.viewer) throw new Error('Your account changed. Please try again.');
        const id = await this.resolveId(record.title);
        if (viewer !== this.viewer) throw new Error('Your account changed. Please try again.');
        if(record.title.type==='game') {
          const child=record.title.game_class==='expansion';
          const revision=record.committed?.revision??record.title.game_state?.revision;
          const saved=await this.request(`games/${child?'children':'entries'}/${id}?confirmed=true&revision=${revision}`,{method:'DELETE'});
          // Independent entries are erased; only children retain private prefill.
          record.title.game_state=child?saved:{subject:record.title.subject,title:record.title.title,
            game_class:record.title.game_class,listed:false,status:null,revision:null,favorite:false};
          if(!child)for(const other of this.records.values()){
            if(other.title.type==='game'&&other.title.base_work_id===id)other.stale=true;
          }
        } else await this.request(`entry/${id}?confirmed=true`, {method:'DELETE'});
        record.committed = null;
        record.favoriteCommitted = false;
        record.stale = false;
        succeeded=true;
        return id;
      } finally {
        record.pending.splice(record.pending.indexOf(operation), 1);
        this.paint(record);
        if(succeeded&&viewer===this.viewer&&[...this.records.values()].includes(record))this.committed(record.title,null);
      }
    });
    record.tail = task;
    return task;
  }
  writeLibrary(title: EditorTitle, desired: boolean) {
    if(title.type==='game')return Promise.reject(new Error('Game ownership is separate from tracking.'));
    const record = this.record(title)!;
    const viewer = this.viewer;
    const operation = {desired};
    const paint = () => {
      record.title.editor_library = {...(record.libraryCommitted || {available:true, desired:false}),
        desired:record.libraryPending.at(-1)?.desired ?? record.libraryCommitted?.desired ?? false};
      if ([...this.records.values()].includes(record)) this.changed(record.title);
    };
    record.libraryPending.push(operation);
    paint();
    const task = record.tail.catch(() => {}).then(async () => {
      try {
        if (viewer !== this.viewer) throw new Error('Your account changed. Please try again.');
        const id = await this.resolveId(record.title);
        if (viewer !== this.viewer) throw new Error('Your account changed. Please try again.');
        const state = await this.request(`library/${id}`, {method:'PUT', headers:{'Content-Type':'application/json'}, body:JSON.stringify({in_library:desired})});
        record.libraryCommitted = {available:true, desired:state.desired===true};
        return state;
      } finally {
        record.libraryPending.splice(record.libraryPending.indexOf(operation), 1);
        paint();
      }
    });
    record.tail = task;
    return task;
  }
  private mobileArtwork(){return typeof matchMedia!=='undefined'&&matchMedia('(max-width:650px)').matches;}
  onArtworkReady(listener:()=>void,signal:AbortSignal){
    if(signal.aborted)return;
    this.artworkListeners.add(listener);
    signal.addEventListener('abort',()=>this.artworkListeners.delete(listener),{once:true});
  }
  decodedImage(src?:string) { return this.decodedArtwork.get(src); }
  warmSeasonPoster(src?:string,priority=true) {
    return src ? this.decodedArtwork.warm(src,priority) : Promise.resolve();
  }
  private backdropURL(title:EditorTitle,path=title.backdrop) {
    if(this.mobileArtwork())return responsiveArtwork(path,{size:'w780'})?.src;
    return detailHeroArtwork(path)?.src;
  }
  private fallbackURLs(title:EditorTitle,path=title.backdrop) {
    return (title.backdrop_fallbacks||[])
      .filter(url=>artworkIdentity(url)!==artworkIdentity(path||''))
      .map(url=>this.backdropURL(title,url)).filter((src):src is string=>!!src);
  }
  private compactListHero(title:EditorTitle) {
    if(title.editor_hero)return title.editor_hero;
    const source=title.pinned_banner||title.backdrop||'';
    const identity=artworkIdentity(source);
    if(/^(igdb|tmdb):/.test(identity))return responsiveArtwork(source,{size:'w780'})?.src;
    const steamgrid=/^https:\/\/cdn2\.steamgriddb\.com\/(?:file\/sgdb-cdn\/)?hero\/([a-f0-9]{32})\.(?:png|jpe?g|webp)$/.exec(source);
    if(steamgrid)return `https://cdn2.steamgriddb.com/hero_thumb/${steamgrid[1]}.jpg`;
    const metahub=/^https:\/\/images\.metahub\.space\/background\/(?:high|medium|small)\/(tt\d+)\/img$/.exec(source);
    if(metahub)return `https://images.metahub.space/background/small/${metahub[1]}/img`;
  }
  private listHeroSources(title:EditorTitle,route:ArtworkRoute) {
    const compact=this.compactListHero(title);
    const alternateFormat=compact?.startsWith('https://cdn2.steamgriddb.com/hero_thumb/')?
      compact.replace(/\.jpg$/,'.png'):undefined;
    const mobileGameScene=title.type==='game'&&!title.pinned_banner&&title.backdrop_mobile?
      responsiveArtwork(title.backdrop_mobile,{size:'w780'})?.src:undefined;
    return [...new Set([compact,alternateFormat,mobileGameScene,...this.fallbackURLs(title),this.backdropURL(title)])]
      .filter((src):src is string=>!!src&&!/^https:\/\/cdn2\.steamgriddb\.com\/(?:file\/sgdb-cdn\/)?hero\//.test(src))
      .map(src=>cacheArtworkSource(src,route));
  }
  private async warmListHero(record:RecordState,route:ArtworkRoute,signal?:AbortSignal) {
    for(const src of this.listHeroSources(record.title,route)){
      if(signal?.aborted||this.record(record.title)!==record)return false;
      await this.decodedArtwork.warm(src,true,signal);
      if(this.decodedArtwork.get(src))return true;
    }
    return false;
  }
  async prepareArtwork(title:EditorTitle,posterSrc?:string,backdropSrc?:string,signal?:AbortSignal,profileList=false,route:ArtworkRoute='direct'){
    if(signal?.aborted)return;
    const record=this.record(title)!;
    const original=record.title.backdrop;
    const initialHero=record.title.editor_hero;
    const initialFallbacks=record.title.backdrop_fallbacks;
    if(profileList){
      this.rememberPoster(title,posterSrc);
      if(await this.warmListHero(record,route,signal)||signal?.aborted||this.record(title)!==record)return;
    }
    const warm=profileList?undefined:this.warmArtwork(record.title,posterSrc,backdropSrc,true);
    const state=record.title.background_status?.state;
    const mobileGame=title.type==='game'&&this.mobileArtwork();
    // An empty projection can predate primary metadata publication. Direct
    // intent may recheck it even when optional banner acquisition is unavailable.
    const needsRead=!record.displayedHero&&(!original||!mobileGame&&(state==='pending'||state==='deferred'));
    if(record.artworkReadSignal?.aborted){
      record.artworkRead=undefined;
      record.artworkReadSignal=undefined;
      record.artworkRetry=undefined;
    }
    if(needsRead&&title.id&&!record.artworkRead&&Date.now()>=(record.artworkRetry||0)){
      const path=title.type==='game'?`games/works/${title.id}/background${mobileGame?'?provider=igdb':''}`:`title/${title.id}/background`;
      record.artworkRetry=Date.now()+30_000;
      // Game acquisition already has a 20s provider budget. Do not abandon its
      // shared lookup at 8s while an open editor is waiting for its first hero.
      const timeout=AbortSignal.timeout(title.type==='game'?25000:8000);
      const requestSignal=signal?AbortSignal.any([signal,timeout]):timeout;
      const read=this.request(path,{signal:requestSignal}).then(async data=>{
        if(requestSignal.aborted||this.record(title)!==record||record.displayedHero)return;
        if(title.type==='game'&&!original&&!data.backdrop){
          // A list may contain a game before its IGDB primary is published.
          // Join the existing primary acquisition instead of requiring a details visit.
          const metadata=await this.request(`games/works/${title.id}/metadata?primary=true`,{signal:requestSignal});
          if(metadata.primary)data={...data,...metadata.primary};
          else if(!metadata.primary_ready)data={...data,background_status:{state:'pending',retry_after:10}};
        }
        if(requestSignal.aborted||this.record(title)!==record||record.displayedHero)return;
        record.title.background_status=data.background_status;
        record.title.backdrop_fallbacks=data.backdrop_fallbacks;
        record.artworkRetry=Date.now()+Math.max(30,data.background_status?.retry_after||0)*1000;
        if(title.type==='game'){
          record.title.pinned_banner=data.pinned_banner;
        }
        const chosen=title.type==='game'?gameHeroChoice({...record.title,backdrop:data.backdrop,backdrop_mobile:data.backdrop},this.viewer,mobileGame):data.backdrop;
        if(title.type==='game')record.title.editor_hero=chosen===data.backdrop?data.editor_hero:undefined;
        this.applyArtwork(record,{backdrop:chosen});
        if(!profileList&&chosen&&chosen!==original)void this.warmArtwork(record.title,posterSrc,backdropSrc,true);
      }).catch(()=>{}).finally(()=>{
        if(record.artworkRead!==read)return;
        if(signal?.aborted)record.artworkRetry=undefined;
        record.artworkRead=undefined;
        record.artworkReadSignal=undefined;
      });
      record.artworkRead=read;
      record.artworkReadSignal=signal;
    }
    if(profileList){
      await record.artworkRead;
      if(record.title.backdrop!==original||record.title.editor_hero!==initialHero||
        record.title.backdrop_fallbacks!==initialFallbacks)await this.warmListHero(record,route,signal);
      return;
    }
    await warm;
    if(signal?.aborted||this.record(title)!==record)return;
    if(this.artwork(record.title).backdropImage)return;
    await record.artworkRead;
    if(signal?.aborted||this.record(title)!==record)return;
    if(record.title.backdrop!==original)await this.warmArtwork(record.title,posterSrc,backdropSrc,true);
    if(this.artwork(record.title).backdropImage)return;
    for(const src of this.fallbackURLs(record.title)){
      if(signal?.aborted)return;
      await this.decodedArtwork.warm(src,true);
      if(this.decodedArtwork.get(src))return;
    }
  }
  rememberPoster(title: EditorTitle, src?:string) {
    if(src&&title.poster&&artworkIdentity(src)===artworkIdentity(title.poster))this.record(title)!.posterSrc=src;
  }
  predictListHero(title: EditorTitle,route:ArtworkRoute='direct') {
    const image=this.compactListHero(this.get(title));
    return image?this.decodedArtwork.warm(cacheArtworkSource(image,route)):Promise.resolve();
  }
  warmArtwork(title: EditorTitle, posterSrc?: string, backdropSrc?:string,priority=false) {
    const record = this.record(title)!;
    // A global search opener may sit above a different title's details page.
    // Reuse decoded/displayed sources only when they belong to this title.
    this.rememberPoster(title,posterSrc);
    if (!title.backdrop) return Promise.resolve();
    // A details-page editor reuses the hero's selected source instead of warming another bucket.
    if(backdropSrc&&artworkIdentity(backdropSrc)===artworkIdentity(title.backdrop))record.backdropSrc=backdropSrc;
    const displayed=record.displayedHero;
    record.backdropSrc ||= displayed?.path===title.backdrop?displayed.src:this.backdropURL(title);
    if (!record.backdropSrc) return Promise.resolve();
    return this.decodedArtwork.warm(record.backdropSrc,priority).then(()=>{
      if(this.record(title)===record)this.artworkListeners.forEach(listener=>listener());
    });
  }
  warmMetadata(title:EditorTitle) {
    const record=this.record(title);
    if(!record)return this.seed({...title,entry:null});
    Object.assign(record.title,Object.fromEntries(['title','overview','runtime','release_date','year','genres','tmdb_score']
      .filter(field=>(title as any)[field]!=null).map(field=>[field,(title as any)[field]])));
    // Metadata warming must preserve selected artwork and trigger no image requests.
    record.title.poster ||= title.poster;
    record.title.backdrop ||= title.backdrop;
    return record.title;
  }
  updateArtwork(id:number,artwork:ArtworkUpdate) {
    const record=[...this.records.values()].find(record=>record.title.id===id&&record.title.type!=='game');
    this.applyArtwork(record,artwork);
  }
  updateSubjectArtwork(subject:WorkSubject,artwork:ArtworkUpdate) {
    const title=this.findSubject(subject);
    this.applyArtwork(title?this.record(title):undefined,artwork);
  }
  private applyArtwork(record:RecordState|undefined,artwork:ArtworkUpdate) {
    if(!record)return;
    if(artwork.poster){
      if(artworkIdentity(record.title.poster||'')!==artworkIdentity(artwork.poster))record.posterSrc=undefined;
      record.title.poster=artwork.poster;
    }
    if(artwork.backdrop){
      if(artworkIdentity(record.title.backdrop||'')!==artworkIdentity(artwork.backdrop)){
        record.backdropSrc=undefined;
      }
      record.title.backdrop=artwork.backdrop;
      if(artwork.backdropSrc){
        record.displayedHero={path:artwork.backdrop,src:artwork.backdropSrc,primary:artwork.primaryBackdrop};
        record.backdropSrc=artwork.backdropSrc;
      }
    }
    if('pinnedBanner' in artwork){
      if(record.title.pinned_banner!==artwork.pinnedBanner)record.title.editor_hero=undefined;
      record.title.pinned_banner=artwork.pinnedBanner;
    }
  }
  artwork(title: EditorTitle, posterSrc?: string,profileList=false,route:ArtworkRoute='direct') {
    const record = this.record(title)!;
    const poster = posterSrc || record.posterSrc || responsiveArtwork(title.poster, {size:'w342', route})?.src;
    // Only decoded images are exposed to either the initial paint or a live update.
    const sources=profileList?this.listHeroSources(record.title,route):
      [record.backdropSrc||this.backdropURL(record.title),...this.fallbackURLs(record.title)];
    for(const src of sources){
      const backdropImage=this.decodedArtwork.get(src);
      if(backdropImage)return {poster,backdrop:src,backdropImage};
    }
    return {poster,backdrop:undefined,backdropImage:undefined};
  }
}

export const editorStore = new EditorStore(async (path, options) => {
  const response = await fetch(`/api/proxy/tracking/${path}`, options);
  const data = await response.json().catch(() => ({}));
  if (!response.ok) throw Object.assign(new Error(typeof data.detail === 'string' ? data.detail : 'Unable to save this entry. Try again.'),
    {status:response.status,detail:data.detail});
  return data;
}, title => {
  document.dispatchEvent(new CustomEvent('anylist:editor-state', {detail:title}));
}, (title,patch) => {
  document.dispatchEvent(new CustomEvent('anylist:editor-committed', {detail:{title,patch}}));
});

export function seedEditorPage(root:ParentNode=document) {
  editorStore.scope(document.body.dataset.cacheUser || 'anonymous');
  const list = JSON.parse(root.querySelector('#list-editor-entries')?.textContent || '[]');
  list.forEach((entry: any) => editorStore.seed({...entry, entry:entry.entry ? {...entry.entry, progress:entry.progress, released_episodes:entry.released_episodes, season_position:entry.season_position} : entry}));
  const title = JSON.parse(root.querySelector('#title-editor-data')?.textContent || 'null');
  if (title) editorStore.seed(title);
  const browse = JSON.parse(root.querySelector('#browse-data')?.textContent || '{}');
  [...(browse.payload?.results || []), ...(browse.sections || []).flatMap((section: any) => section.results)]
    .forEach((item: any) => { if ('entry' in item) editorStore.seed(item); });
}
