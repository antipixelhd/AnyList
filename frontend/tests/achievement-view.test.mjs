import test from 'node:test';
import assert from 'node:assert/strict';
import {achievementView} from '../src/lib/achievement-view.ts';

class Element extends EventTarget {
  children=[];dataset={};hidden=false;
  append(...nodes){this.children.push(...nodes);}
  replaceChildren(){this.children=[];}
  querySelectorAll(){return this.children;}
  setAttribute(name,value){this[name]=value;}
  click(){this.dispatchEvent(new Event('click'));}
}
function setup(t){
  const original=globalThis.IntersectionObserver,doc=globalThis.document;
  let callback,observed,disconnected=false;
  globalThis.document={createElement:()=>new Element()};
  globalThis.IntersectionObserver=class{
    constructor(cb,options){callback=cb;assert.equal(options.rootMargin,'500px 0px');}
    observe(node){observed=node;}
    unobserve(){observed=null;}
    disconnect(){disconnected=true;}
  };
  const controller=new AbortController();
  t.after(()=>{controller.abort();globalThis.IntersectionObserver=original;globalThis.document=doc;});
  const rows=new Element(),toggle=new Element(),sentinel=new Element();
  const grouped=new Element(),all=new Element();
  grouped.dataset.achievementView='grouped';all.dataset.achievementView='all';
  toggle.append(grouped,all);
  const pages=[],switches=[];
  const view=achievementView(rows,toggle,sentinel,controller.signal,()=>{
    view.clear();switches.push(view.grouped);
  },()=>pages.push(view.grouped));
  return {view,rows,toggle,sentinel,grouped,all,pages,switches,controller,
    observed:()=>observed,disconnected:()=>disconnected,near:()=>callback([{isIntersecting:true}])};
}
const page={has_groups:true,groups:[{id:'base',name:'Base Game',order:0,total:52},{id:'1',name:'Sea of Sorrow',order:1,total:1}]};

test('grouped by default, full totals across pages and fresh destinations after soft reset',t=>{
  const {view,rows,toggle}=setup(t);
  assert.equal(view.grouped,true);
  view.accept({has_groups:false,groups:[]});
  assert.equal(toggle.hidden,true);
  assert.equal(view.destination(null),rows);
  view.accept(page);
  assert.equal(toggle.hidden,false);
  const first=view.destination(null);
  assert.equal(rows.children[0].children[0].children[1].textContent,'52 achievements');
  view.accept(page);
  assert.equal(view.destination('base'),first);
  view.destination('1');
  assert.equal(rows.children[1].children[0].children[1].textContent,'1 achievement');
  view.clear();view.accept(page);
  assert.notEqual(view.destination('base'),first);
  assert.equal(rows.children.length,1);
});

test('view switches clear sections, preserve flat All and rearm infinite scroll in both modes',t=>{
  const f=setup(t);
  f.view.accept(page);f.view.destination('base');
  f.view.observe(true);assert.equal(f.observed(),f.sentinel);f.near();
  f.all.click();f.all.click();
  assert.equal(f.all['aria-pressed'],'true');
  assert.equal(f.rows.children.length,0);
  f.near();f.view.accept(page);
  assert.equal(f.view.destination('1'),f.rows);
  f.view.observe(true);f.near();
  f.grouped.click();f.view.accept(page);
  assert.notEqual(f.view.destination('1'),f.rows);
  assert.deepEqual(f.switches,[false,true]);
  f.view.observe(true);f.controller.abort();f.near();
  assert.equal(f.disconnected(),true);
  assert.deepEqual(f.pages,[true,false]);
});
