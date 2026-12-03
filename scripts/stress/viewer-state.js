import { browser } from 'k6/browser';
import exec from 'k6/execution';
import { Trend, Rate } from 'k6/metrics';

const origin = 'http://127.0.0.1:57641';
const fixture = JSON.parse(open(__ENV.STRESS_FIXTURE));
const paint = new Trend('first_usable_ms', true);
const failures = new Rate('probe_failed');

export const options = {
  scenarios: {
    viewer: {executor: 'shared-iterations', vus: 1, iterations: 8, maxDuration: '90s',
      options: {browser: {type: 'chromium'}}},
  },
  summaryTrendStats: ['count', 'med', 'p(95)', 'max'],
  thresholds: { probe_failed: ['rate<0.01'] },
};

export default async function () {
  const { scenario } = exec;
  const layout = scenario.iterationInTest % 2 ? 'mobile' : 'desktop';
  const large = scenario.iterationInTest % 4 >= 2;
  const user = fixture.users[large ? 1 : 0];
  const context = await browser.newContext({
    viewport: layout === 'mobile' ? {width: 390, height: 844} : {width: 1440, height: 900},
  });
  let success = false;
  try {
    await context.addCookies([{name: 'token', value: user.token, url: origin}]);
    const page = await context.newPage();
    await page.route(/^https:\/\//, async route => route.abort());
    if (layout === 'mobile') {
      await page.route(/^http:\/\/127\.0\.0\.1:57641\//, async route => {
        await new Promise(resolve => setTimeout(resolve, 75));
        await route.continue();
      });
    }
    const detail = '/title/' + fixture.media[0];
    for (const [phase, path, selector] of [
      ['cold', detail, '[data-media-detail] .detail-heading h1'],
      ['list', '/user/'+user.username+'/movies', '#entry-groups .entry-title-link'],
      ['browse', '/browse?type=movie&sort=popular', '[data-browse-region] .browse-card-title-row a'],
      ['repeat', detail, '[data-media-detail] .detail-heading h1'],
    ]) {
      const start = Date.now();
      const result = await page.goto(origin+path, {waitUntil:'domcontentloaded', timeout:12000});
      if (!result || result.status() !== 200) throw new Error(phase + ' route failed');
      const first = page.locator(selector).nth(0);
      await first.waitFor({state:'visible', timeout:12000});
      if (!(await first.textContent()).includes('Stress Atlas')) throw new Error('Unexpected '+phase+' title');
      paint.add(Date.now()-start, {phase, layout, account:large?'large':'typical'});
    }
    success = true;
  } catch (error) {
    console.warn(String(error));
  } finally {
    failures.add(!success);
    await context.close();
  }
}

export function handleSummary(data) {
  return {[__ENV.STRESS_K6_SUMMARY]: JSON.stringify(data)};
}
