type Group={id:string;name:string;order:number;total:number};
type Page={has_groups:boolean;groups:Group[]};

/** The server streams groups in release order. Create a section only as its first row arrives. */
export function achievementView(rows:HTMLElement,toggle:HTMLElement,sentinel:HTMLElement,signal:AbortSignal,
  switchView:()=>void,loadMore:()=>void){
  const buttons=toggle.querySelectorAll<HTMLButtonElement>('[data-achievement-view]');
  const groupHeaders=new Map<string,HTMLElement>();
  let groups=new Map<string,Group>(),grouped=true;
  const observer=typeof IntersectionObserver==='function'?new IntersectionObserver(entries=>{
    if(!signal.aborted&&!sentinel.hidden&&entries.some(entry=>entry.isIntersecting))loadMore();
  },{rootMargin:'500px 0px'}):undefined;
  const observe=(enabled:boolean)=>{
    observer?.unobserve(sentinel);
    sentinel.hidden=!enabled||signal.aborted;
    if(!sentinel.hidden)observer?.observe(sentinel);
  };
  signal.addEventListener('abort',()=>observer?.disconnect(),{once:true});
  for(const button of buttons)button.addEventListener('click',()=>{
    const next=button.dataset.achievementView==='grouped';
    if(toggle.hidden||next===grouped)return;
    grouped=next;
    for(const option of buttons)option.setAttribute('aria-pressed',String(option===button));
    switchView();
  },{signal});
  return {
    get grouped(){return grouped;},
    observe,
    clear(){
      rows.replaceChildren();
      groupHeaders.clear();
      groups.clear();
      observe(false);
    },
    accept(page:Page){
      toggle.hidden=page.has_groups!==true;
      groups=new Map(grouped&&!toggle.hidden?page.groups.map(group=>[group.id,group]):[]);
    },
    destination(id:string|null){
      const group=groups.get(id??'base');
      if(!group)return rows;
      let list=groupHeaders.get(group.id);
      if(!list){
        const section=document.createElement('li');
        section.className='game-achievement-group';
        section.dataset.achievementGroup=group.id;
        const heading=document.createElement('div');
        heading.className='game-achievement-group-heading';
        const title=document.createElement('h3');
        title.textContent=group.name;
        const count=document.createElement('span');
        count.dataset.achievementGroupCount='';
        count.textContent=String(group.total)+(group.total===1?' achievement':' achievements');
        heading.append(title,count);
        list=document.createElement('ul');
        section.append(heading,list);
        rows.append(section);
        groupHeaders.set(group.id,list);
      }
      return list;
    },
  };
}
