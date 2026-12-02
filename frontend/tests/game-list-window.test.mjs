import test from 'node:test';
import assert from 'node:assert/strict';
import {profileListPages,profileListDemand,ProfileListGeometry} from '../src/lib/profile-list-window.ts';

test('virtual windows are bounded independently of complete library size',()=>{
  const window=new ProfileListGeometry(80).window(-80000,900,100000);
  assert(window.end-window.start<70);
  assert(window.start<1000&&window.end>1000);
  assert.deepEqual(profileListPages(1001,1050,100000),[1000,1020,1040]);
});

test('natural row heights position subsequent rows without changing table dimensions',()=>{
  const geometry=new ProfileListGeometry(56);
  assert.equal(geometry.offset(2000),112000);
  assert.equal(geometry.measure(2,74),true);
  assert.equal(geometry.offset(2),112);
  assert.equal(geometry.offset(3),186);
  assert.equal(geometry.offset(2000),112018);
  assert.equal(geometry.measure(2,74),false);
  geometry.measure(2,56);
  assert.equal(geometry.offset(2000),112000);
});

test('measured mobile wrapping preserves stable windows and complete scroll extent',()=>{
  const geometry=new ProfileListGeometry(68);
  geometry.measure(1,86);geometry.measure(5,104);
  assert.equal(geometry.offset(6),462);
  assert.deepEqual(geometry.window(-geometry.offset(1900),800,2000),{start:1897,end:1912});
  assert.deepEqual(geometry.window(10000,800,2000),{start:0,end:0});
});
test('direct bottom jumps acquire destination pages without traversing the library',()=>{
  const window=new ProfileListGeometry(80).window(-159100,900,2000);
  assert.equal(window.end,2000);
  assert.deepEqual(profileListPages(window.start,window.end,2000),[1980]);
  assert.deepEqual(profileListPages(450,450,2000),[]);
  assert.deepEqual(profileListPages(399,451,2000),[380,400,420,440]);
});
test('groups outside the viewport produce no rows and mobile uses its actual geometry',()=>{
  assert.deepEqual(new ProfileListGeometry(80).window(10000,900,2000),{start:0,end:0});
  assert.deepEqual(new ProfileListGeometry(80).window(-200000,900,2000),{start:2000,end:2000});
  const mobile=new ProfileListGeometry(68).window(-6800,800,2000);
  assert(mobile.start<100&&mobile.end>100);
});

test('first viewport uses its SSR page and a near-boundary scroll adds just the next window',()=>{
  const geometry=new ProfileListGeometry(56);
  for(const height of [844,900]){
    const first=geometry.window(0,height,135);
    assert.deepEqual(profileListPages(first.start,first.end,135),[0]);
    const scrolled=geometry.window(-560,height,135,240);
    assert.deepEqual(profileListPages(scrolled.start,scrolled.end,135),[0,20]);
  }
});

test('cold jump schedules both visible pages before the previous overscan page',()=>{
  const geometry=new ProfileListGeometry(56), top=-56*100;
  const pages=range=>profileListPages(range.start,range.end,400);
  const visible=pages(geometry.window(top,1300,400,0,0));
  const nearby=pages(geometry.window(top,1300,400,500));
  assert.deepEqual([...profileListDemand(visible,nearby)].slice(0,3),[100,120,80]);
});

test('the first pixel of the next row admits its page',()=>{
  const geometry=new ProfileListGeometry(56);
  for(const [height,expected] of [[1120,[0]],[1120.25,[0,20]]]){
    const range=geometry.window(0,height,135);
    assert.deepEqual(profileListPages(range.start,range.end,135),expected);
  }
});
