import { browser } from 'k6/browser';
import exec from 'k6/execution';
import { Rate, Trend } from 'k6/metrics';

const origin = 'http://127.0.0.1:57641';
const fixture = JSON.parse(open(__ENV.STRESS_FIXTURE));
const failed = new Rate('probe_failed');
const editorMs = new Trend('editor_ms', true);

export const options = {
  scenarios: {
    profile: {executor:'shared-iterations', vus:1, iterations:4, maxDuration:'100s',
      options:{browser:{type:'chromium'}}},
  },
  thresholds: {probe_failed:['rate<0.01']},
};

async function openEditor(page, selector) {
  const action = page.locator(selector).nth(0);
  await action.waitFor({state:'visible', timeout:12000});
  const started = Date.now();
  await action.click();
  await page.locator('#tracking-editor[open] textarea[name="notes"]').waitFor({state:'visible', timeout:12000});
  editorMs.add(Date.now()-started);
  await page.evaluate(() => document.querySelector('#tracking-editor').close());
}

export default async function () {
  const turn = exec.scenario.iterationInTest;
  const user = fixture.users[turn < 2 ? 0 : 1];
  const mobile = turn % 2 !== 0;
  const context = await browser.newContext({viewport: mobile ? {width:390,height:844} : {width:1440,height:900}});
  const ledger = [];
  let list;
  let success = false;
  try {
    await context.addCookies([{name:'token',value:user.token,url:origin}]);
    list = await context.newPage();
    await list.route(/^https:\/\//, route => route.abort());
    if(mobile) await list.throttleNetwork({latency:75,download:500000,upload:125000});
    list.on('request', request => ledger.push(request.url()));
    await list.goto(origin+'/user/'+user.username+'/movies',{waitUntil:'domcontentloaded'});
    await list.locator('#entry-groups .entry-title-link').nth(0).waitFor({state:'visible',timeout:12000});
    const seed = await list.evaluate(() => {
      return {total:Number(document.querySelector('[data-virtual-list]').dataset.listTotal),
        mountedRows:document.querySelectorAll('#entry-groups .entry-title-link').length,
        firstHref:document.querySelector('#entry-groups .entry-title-link').getAttribute('href')};
    });
    const before = ledger.length;
    await openEditor(list,'#entry-groups [data-edit-entry]');
    const listEditor = ledger.slice(before).filter(url => url.includes('/tracking/editor/')).length;
    const indexReads = ledger.filter(url => /\/movie\/index(?:\?|$)/.test(url)).length;
    if(listEditor)throw Error('An existing list row made a fresh editor request');
    const beforeDetail = ledger.length;
    await list.locator('#entry-groups .entry-title-link').nth(0).click();
    await openEditor(list,'[data-status-label][data-edit-entry]');
    const detailEditor = ledger.slice(beforeDetail).filter(url => url.includes('/tracking/editor/')).length;
    if(detailEditor)throw Error('A title with a seeded editor made a fresh editor request');
    console.log(JSON.stringify({profileReuse:{turn,mobile,seed,listEditor,detailEditor,indexReads}}));
    success = true;
  } catch(error) {
    console.warn(String(error));
  } finally {
    failed.add(!success);
    if(list) await list.close();
    await context.close();
  }
}

export function handleSummary(data) {
  return {[__ENV.STRESS_K6_SUMMARY]: JSON.stringify(data)};
}
