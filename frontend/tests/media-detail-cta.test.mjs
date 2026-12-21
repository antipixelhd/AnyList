import assert from 'node:assert/strict';
import {readFileSync} from 'node:fs';
import test from 'node:test';

const component=readFileSync(new URL('../src/components/MediaDetailPage.astro',import.meta.url),'utf8');
const styles=readFileSync(new URL('../src/styles/media-details.css',import.meta.url),'utf8');

function showLoggedOutCta({signedIn,title,trackable,gameTitle,publicGame}) {
  return !signedIn && !!title && (trackable || (gameTitle && publicGame));
}

test('logged-out media detail CTA covers movies, series, and public games',()=>{
  for (const type of ['movie','series']) {
    assert.equal(showLoggedOutCta({signedIn:false,title:{type},trackable:true,gameTitle:false,publicGame:false}),true,type);
  }
  assert.equal(showLoggedOutCta({signedIn:false,title:{type:'game'},trackable:false,gameTitle:true,publicGame:true}),true,'public game');
  assert.equal(showLoggedOutCta({signedIn:true,title:{type:'game'},trackable:false,gameTitle:true,publicGame:true}),false,'signed-in public game');
});

test('detail component keeps tracking availability separate from the logged-out CTA',()=>{
  assert.match(component,/const trackable=title&&\(screenTitle\|\|gameTitle\)&&title\.tracking_available!==false;/);
  assert.match(component,/const showLoggedOutCta=!signedIn&&!!title&&\(trackable\|\|\(gameTitle&&publicGame\)\);/);
  assert.match(component,/\{\(signedIn&&trackable\|\|showLoggedOutCta\)&&<section class="lab-tracking media-tracking"/);
  assert.match(component,/class="lab-primary-button media-login-cta" href=\{login\}>Sign in to track &amp; rate/);
  assert.match(component,/\{signedIn&&gameTitle&&!gameChild&&<GameProgress/);
});

test('logged-out CTA fills the sidebar and escapes the narrow mobile tracking grid',()=>{
  assert.match(styles,/\.media-detail \.media-tracking \.media-login-cta \{[\s\S]*?width:100%; min-height:var\(--media-control-height\)/);
  assert.match(styles,/\.media-detail \.media-tracking:has\(\.media-login-cta\) \{ display:flex; gap:17px; \}/);
  assert.match(styles,/\.media-detail \.media-tracking \.media-login-cta:focus-visible \{[\s\S]*?outline:2px solid var\(--blue\)/);
});
