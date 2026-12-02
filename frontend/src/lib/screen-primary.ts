import {detailBrowseHref,detailInformationRows,detailSynopsis,mobileFactRows,prepareDetail,type DetailInformationRow,type MobileFactGroup} from './media-detail-data';
import {mountContributorBiography,unmountContributorBiography} from './contributor-biography';
import {type DetailLoadState} from './detail-background';
import {episodeCountdownLabel} from './episode-countdown';
import {setLocalDateTime} from './date-time-dom';

/** Public-only reconciliation. Editors, season progress and selected art keep their owners. */
export function publishScreenPrimary(root:HTMLElement,data:Record<string,any>,id:number,status:DetailLoadState,signal:AbortSignal) {
  if(signal.aborted||data.id!==id||data.type!==root.dataset.mediaKind||!['movie','series'].includes(data.type))return false;
  const title=prepareDetail(data),pending=status.pending===true;
  root.dataset.screenPrimaryPending=String(pending);
  if(typeof data.tmdb_score==='number'&&data.tmdb_score>0){
    for(const node of root.querySelectorAll<HTMLElement>('[data-detail-score="tmdb_score"]')){
      if(node.textContent?.trim())continue;
      node.textContent=String(Number(data.tmdb_score.toFixed(1)));
      const row=node.closest<HTMLElement>('p,[data-mobile-score]');
      if(row)row.hidden=false;
      const section=node.closest<HTMLElement>('.lab-public-score');
      if(section)section.hidden=false;
    }
  }
  // The visible hero owns the text it had at first paint. Background reads
  // can supply missing copy in Information without resizing the opening.
  const rows = detailInformationRows(title, pending);
  const original = root.querySelector<HTMLElement>('[data-screen-original-title]');
  if (original?.hidden && title.original_title?.trim().toLocaleLowerCase() !== title.title.trim().toLocaleLowerCase() && title.original_title) {
    rows.push({label:'Original title',value:title.original_title});
  }
  if (root.querySelector<HTMLElement>('[data-screen-tagline]')?.hidden && title.tagline) {
    rows.push({label:'Tagline',value:title.tagline});
  }
  if (!root.querySelector('[data-screen-genres] a,[data-screen-genres] span') && title.genres.length) {
    rows.push({label:'Genres',items:title.genres.map(name=>({name,url:detailBrowseHref(title.type,{genre:name})}))});
  }
  const rowNode=(row:DetailInformationRow)=>{
    const node=document.createElement('div'),term=document.createElement('dt'),value=document.createElement('dd');
    node.dataset.detailFact=row.label;node.dataset.factSignature=JSON.stringify(row);term.textContent=row.label;
    if(row.pending){const skeleton=document.createElement('span');skeleton.className='detail-value-skeleton';skeleton.setAttribute('aria-hidden','true');node.dataset.factPending='true';value.append(skeleton);}
    else if(row.items)row.items.forEach(person=>{
      const entry=document.createElement('span');entry.className='media-fact-entry';
      let link:URL|undefined;
      try{if(person.url){const candidate=new URL(person.url,location.origin);if(candidate.origin===location.origin||candidate.protocol==='https:')link=candidate;}}catch{}
      if(link){const anchor=document.createElement('a');anchor.href=link.href;anchor.textContent=person.name;entry.append(anchor);}else entry.textContent=person.name;
      value.append(entry);
    });
    else if(row.airing){
      const label=document.createElement('span');
      label.className='media-airing-status';label.textContent=row.value||'';value.append(label);
      if(row.airing.dateTime){
        const countdown=document.createElement('episode-countdown'),time=document.createElement('time');
        countdown.dataset.position=row.airing.position;countdown.setAttribute('role','timer');
        time.dateTime=row.airing.dateTime;
        time.textContent=episodeCountdownLabel(row.airing.position,row.airing.dateTime);
        countdown.append(time);value.append(countdown);
      }
    }else if(row.date){
      const time=document.createElement('time');
      setLocalDateTime(time,row.date);
      value.append(time);
    }else value.textContent=row.value||'';
    node.append(term,value);return node;
  };
  root.querySelectorAll<HTMLElement>('[data-screen-facts]').forEach(list=>{
    const group=list.dataset.screenFacts as MobileFactGroup|'';
    const listRows=group?mobileFactRows(rows,group,title.type):rows;
    const previous=new Map([...list.children].map(node=>[(node as HTMLElement).dataset.detailFact,node as HTMLElement]));
    let anchor:ChildNode|null=list.firstChild;
    for(const row of listRows){
      let node=previous.get(row.label);previous.delete(row.label);
      // A retry cannot blank an already usable fact.
      if(!node||!(row.pending&&node.dataset.factPending!=='true')&&node.dataset.factSignature!==JSON.stringify(row)){
        const next=rowNode(row);if(node){if(anchor===node)anchor=next;node.replaceWith(next);}node=next;
      }
      if(node!==anchor)list.insertBefore(node,anchor);
      anchor=node.nextSibling;
    }
    previous.forEach(node=>node.remove());
    if(pending)list.setAttribute('aria-busy','true');else list.removeAttribute('aria-busy');
  });
  const year=root.querySelector<HTMLElement>('[data-screen-year]');
  if(year&&title.year&&!year.textContent?.trim()){
    const link=document.createElement('a');link.textContent=title.year;link.href=detailBrowseHref(title.type,{year:title.year})!;
    year.replaceChildren(link);year.hidden=false;
  }
  const synopsis=root.querySelector<HTMLElement>('[data-detail-synopsis]'),text=synopsis?.querySelector<HTMLElement>('[data-biography-text]');
  if(synopsis&&text&&(text.classList.contains('detail-synopsis-skeleton')||synopsis.dataset.screenSynopsisReady!=='true')){
    if(title.overview||!pending){
      unmountContributorBiography(synopsis);
      const copy=detailSynopsis(title.overview);
      text.replaceChildren(document.createTextNode(copy.lead||'No synopsis available yet.'));
      const ellipsis=document.createElement('span'),rest=document.createElement('span');
      ellipsis.dataset.biographyEllipsis='';ellipsis.textContent='…';ellipsis.hidden=!copy.shortened;
      rest.dataset.biographyRest='';rest.textContent=copy.rest;rest.hidden=true;text.append(ellipsis,rest);
      text.classList.remove('detail-synopsis-skeleton');text.removeAttribute('aria-busy');
      synopsis.querySelector('[data-biography-toggle]')?.remove();
      if(copy.expandable||copy.lead){
        const button=document.createElement('button');button.type='button';button.className='lab-text-button';button.dataset.biographyToggle='';
        if(!copy.expandable)button.dataset.mobileSynopsisOnly='';
        button.textContent='Read more';button.setAttribute('aria-expanded','false');button.setAttribute('aria-controls','detail-synopsis');
        synopsis.append(button);mountContributorBiography(synopsis,signal);
      }
      synopsis.dataset.screenSynopsisReady=String(!!title.overview);
    }
  }
  return true;
}
