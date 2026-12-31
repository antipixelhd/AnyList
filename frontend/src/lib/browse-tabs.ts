export type BrowseTab='movie'|'series'|'game';

const commonFields = ['q', 'view'];
const screenFields = ['genres', 'start', 'end', 'provider', 'region', 'min_score'];
const sharedGenres = new Set(['16','35','80','99','18','10751','9648','37']);
const movieGenres = new Set(['28','12','14','36','27','10402','10749','878','10770','53','10752']);
const seriesGenres = new Set(['10759','10762','10763','10764','10765','10766','10767','10768']);
const toSeries: Record<string,string> = {'28':'10759','12':'10759','14':'10765','878':'10765','10752':'10768'};
const toMovie: Record<string,string[]> = {'10759':['28','12'],'10765':['878','14'],'10768':['10752']};

function screenGenres(value: string, tab: 'movie'|'series') {
  const ids = value.split(',').filter(Boolean).flatMap(id => {
    if (id.startsWith('name:') || sharedGenres.has(id) || (tab==='movie'?movieGenres:seriesGenres).has(id)) return [id];
    return tab==='series' ? (toSeries[id] ? [toSeries[id]] : []) : toMovie[id] || [];
  });
  return [...new Set(ids)].slice(0,12).join(',');
}

function browseStatus(value: string, tab: BrowseTab) {
  if (value === 'upcoming') return value;
  if (value === 'released' || value === 'finished') return tab === 'series' ? 'finished' : 'released';
  return tab === 'series' ? value : '';
}

export function sortAfterBrowseStatus(sort: string, status: string) {
  return sort === 'upcoming' && status !== 'upcoming' ? 'newest' : sort;
}

/** Share search, layout and compatible statuses across media. Other facets stay screen-specific. */
export function createBrowseTabContext(region = '') {
  const common = new URLSearchParams(), screen = new URLSearchParams();
  if (region) screen.set('region', region);
  let moreOpen: boolean | undefined;
  let status: string | undefined;
  const copy = (names: string[], input: URLSearchParams, output: URLSearchParams) => {
    for (const name of names) output.set(name, input.get(name) || '');
  };
  return {
    capture(tab: BrowseTab, values: URLSearchParams, open?: boolean) {
      copy(commonFields, values, common);
      common.set('q',values.get('q')?.trim() || '');
      const selectedStatus = values.get('status') ?? (values.get('sort') === 'upcoming' ? 'upcoming' : '');
      // Another tab can show its default while a Series-only status is retained.
      const defaultStatus = tab === 'game' && values.get('view') === 'timeline' ? 'released' : '';
      if (status === undefined || (browseStatus(status, tab) || defaultStatus) !== (selectedStatus || defaultStatus)) {
        status = selectedStatus || defaultStatus;
      }
      if (tab==='game') return;
      const previous = screen.get('genres') || '';
      copy(screenFields, values, screen);
      const selected = (screen.get('genres') || '').split(',').filter(Boolean);
      // Keep original IDs for carried selections, and keep genres that only
      // exist on the other tab available when returning there.
      const retained = previous.split(',').filter(id => id &&
        screenGenres(id,tab).split(',').filter(Boolean).every(part => selected.includes(part)));
      const projected = new Set(screenGenres(retained.join(','),tab).split(','));
      screen.set('genres',[...retained,...selected.filter(id=>!projected.has(id))].join(','));
      moreOpen = open;
    },
    forTab(tab: BrowseTab) {
      const values = new URLSearchParams(common);
      if (tab!=='game') {
        for (const [name,value] of screen) values.set(name,value);
        if (values.has('genres')) values.set('genres',screenGenres(values.get('genres') || '',tab));
      }
      if (status !== undefined) values.set('status', browseStatus(status, tab));
      return {values, moreOpen:tab==='game'?undefined:moreOpen};
    },
  };
}

export function browseTabHref(tab: BrowseTab, values: URLSearchParams, current?: string) {
  const old = new URLSearchParams(current?.split('?').slice(1).join('?'));
  old.delete('static');
  for (const [name,value] of values) {
    if (value && !(name==='view' && value==='grid') && !(name==='min_score' && value==='0')) old.set(name,value);
    else old.delete(name);
  }
  const status = values.get('status'), sort = old.get('sort');
  if (tab !== 'game' && status !== null && sort) old.set('sort', sortAfterBrowseStatus(sort, status));
  if (tab==='series') old.set('type','series');
  return `${tab==='game'?'/browse/games':'/browse'}${old.size?'?'+old:''}`;
}

export type ApplyBrowseTabContext = (values: URLSearchParams, moreOpen?: boolean, replaceAll?: boolean) => void;

export function browseTab(url:URL):BrowseTab|undefined {
  const path=url.pathname.replace(/\/$/,'');
  if(path==='/browse/games')return 'game';
  if(path!=='/browse')return;
  return url.searchParams.get('type')==='series'||url.searchParams.get('media_type')==='series'?'series':'movie';
}

/** One owned load per tab; switching subscribers never cancels useful warming. */
export function createBrowseTabs<T>(load:(tab:BrowseTab,signal:AbortSignal)=>Promise<T>,signal:AbortSignal){
  const values=new Map<BrowseTab,T>(),flights=new Map<BrowseTab,Promise<T>>();
  signal.addEventListener('abort',()=>{values.clear();flights.clear();},{once:true});
  return {
    set(tab:BrowseTab,value:T){if(!signal.aborted)values.set(tab,value);},
    peek(tab:BrowseTab){return values.get(tab);},
    get(tab:BrowseTab):Promise<T>{
      if(signal.aborted)return Promise.reject(new DOMException('Aborted','AbortError'));
      if(values.has(tab))return Promise.resolve(values.get(tab)!);
      const pending=flights.get(tab);if(pending)return pending;
      const task=load(tab,signal).then(value=>{
        if(signal.aborted)throw new DOMException('Aborted','AbortError');
        values.set(tab,value);return value;
      }).finally(()=>{if(flights.get(tab)===task)flights.delete(tab);});
      flights.set(tab,task);return task;
    },
  };
}

export const browsePanelActive=(root:HTMLElement)=>root.isConnected&&!root.hidden&&!root.inert&&!root.hasAttribute('data-browse-waiting');
let browseInteractionPosition:{x:number;y:number}|undefined;
if(typeof document!=='undefined')document.addEventListener('pointerdown',event=>{
  const target=event.target instanceof Element?event.target:null;
  if(!browseInteractionPosition&&target?.closest('[data-browse-page] button,[data-browse-page] input,[data-browse-page] select,[data-browse-page] [role="option"]'))browseInteractionPosition={x:scrollX,y:scrollY};
},{capture:true,passive:true});
export const consumeBrowseInteractionPosition=()=>{
  const position=browseInteractionPosition;
  browseInteractionPosition=undefined;
  return position;
};
export function saveBrowseReturnView(){
  if(typeof document!=='undefined')document.dispatchEvent(new Event('anylist:save-return-view'));
}
export function pushBrowseUrl(url:string,position?:{x:number;y:number}){
  if(new URL(url,location.href).href===location.href)return;
  const state=history.state;
  const index=typeof state?.index==='number'?state.index:0;
  const savedX=position?.x??scrollX,savedY=position?.y??scrollY;
  const key=()=>typeof crypto!=='undefined'&&'randomUUID' in crypto?crypto.randomUUID():`${Date.now()}-${Math.random()}`;
  history.replaceState({...state,index,scrollX:savedX,scrollY:savedY,browseScrollX:savedX,browseScrollY:savedY,__anyListScrollPoint:{x:savedX,y:savedY}},'');
  history.pushState({...state,index:index+1,scrollX:0,scrollY:0,browseScrollX:0,browseScrollY:0,__anyListScrollKey:key(),__anyListScrollPoint:{x:0,y:0}},'',url);
  window.dispatchEvent(new Event('anylist:history-entry'));
  window.scrollTo({top:0,left:0,behavior:'instant'});
}

export function setBrowsePanelUrl(root:HTMLElement,url:string,mode:'replace'|'push'='replace',position?:{x:number;y:number}){
  root.dataset.browseUrl=url;
  root.dispatchEvent(new Event('anylist:browse-url'));
  if(!browsePanelActive(root))return;
  if(mode==='push')pushBrowseUrl(url,position);
  else history.replaceState(history.state,'',url);
}
export function browseElement<T extends HTMLElement>(root:HTMLElement,selector:string){
  return (root.querySelector<T>(selector.replace(/#([\w-]+)/g,'[data-browse-id="$1"]'))||root.querySelector<T>(selector))!;
}

/** Retained panels coexist, so label/ARIA targets must have distinct identities. */
export function scopeBrowseIds(root:HTMLElement,tab:BrowseTab){
  const ids=new Map<string,string>();
  root.querySelectorAll<HTMLElement>('[id]').forEach(node=>{
    const original=node.dataset.browseId||node.id;
    ids.set(node.id,`browse-${tab}-${original}`);node.dataset.browseId=original;node.id=`browse-${tab}-${original}`;
  });
  root.querySelectorAll<HTMLElement>('[for],[form],[aria-controls],[aria-labelledby],[aria-describedby]').forEach(node=>{
    for(const name of ['for','form','aria-controls','aria-labelledby','aria-describedby']){
      const value=node.getAttribute(name);if(value)node.setAttribute(name,value.split(/\s+/).map(id=>ids.get(id)||id).join(' '));
    }
  });
}
