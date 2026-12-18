import {returnViewFreshness} from './return-view-cache.ts';

/** Route-local state for retained profile panels, including detached panels. */
export function profilePanelKey(url:URL){
  const match=url.pathname.match(/^\/user\/([^/]+)(?:\/(movies|series|list|games|stats(?:\/games)?|favorites|social|library))?\/?$/);
  if(!match)return;
  try{return {username:decodeURIComponent(match[1]),key:match[2]||'overview'};}
  catch{return;}
}
export function profileTabDirection(nav:HTMLElement,from:string|undefined,to:string|undefined){
  const tab=(key?:string)=>key==='stats/games'?'stats':key;
  const order=Array.from(nav.querySelectorAll<HTMLAnchorElement>('a[href]'),link=>tab(profilePanelKey(new URL(link.href))?.key));
  const start=order.indexOf(tab(from)),end=order.indexOf(tab(to));
  if(!from||!to||start<0||end<0||start===end)return 0;
  return end>start?1:-1;
}

export const isProfileList = (key:string) => ['movies','series','list','games'].includes(key);
export const isProfileSummary = (key:string) => ['overview','favorites','social','library'].includes(key);
export const profileRefreshAge = returnViewFreshness;
export function panelActive(root:HTMLElement){return root.isConnected&&!root.closest('[hidden],[inert],[data-profile-waiting]');}
export function panelUrl(root:HTMLElement){if(panelActive(root))return location.href;return root.closest<HTMLElement>('[data-profile-url]')?.dataset.profileUrl||location.href;}
export function setPanelUrl(root:HTMLElement,url:string|URL,push=false){
  const panel=root.closest<HTMLElement>('[data-profile-url]');
  if(panel)panel.dataset.profileUrl=String(url);
  if(panelActive(root)){
    if(push)history.pushState(history.state,'',url);else history.replaceState(history.state,'',url);
  }
}

const waitingControls=new WeakMap<HTMLElement,Map<HTMLElement,boolean>>();
/** Keep domain navigation usable while outgoing data stays visible but read-only. */
export function setPanelWaiting(root:HTMLElement,waiting:boolean){
  root.toggleAttribute('data-profile-waiting',waiting);
  if(waiting){
    if(waitingControls.has(root))return;
    const states=new Map<HTMLElement,boolean>();
    root.querySelectorAll<HTMLElement>('.list-shell,.overview-sidebar,.overview-heading,.overview-results,.overview-pending').forEach(node=>{states.set(node,node.inert);node.inert=true;});
    waitingControls.set(root,states);
  }else{
    waitingControls.get(root)?.forEach((inert,node)=>node.inert=inert);waitingControls.delete(root);
  }
}
