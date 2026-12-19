import { readFileSync } from 'node:fs';
import { createRequire } from 'node:module';
import { setTimeout as delay } from 'node:timers/promises';

const require = createRequire(process.env.STRESS_PLAYWRIGHT_MANIFEST);
const { chromium } = require('playwright-core');
const [fixturePath, start, duration] = process.argv.slice(2);
const { users, media } = JSON.parse(readFileSync(fixturePath, 'utf8'));
const user = users.at(-1);
const origin = 'http://127.0.0.1:57641';
const profile = '/user/' + user.username;
const plans = [
  ['detail_warm', '/title/' + media[0], '[data-media-detail] .detail-heading h1', 'Stress Atlas 8000000'],
  ['profile', profile + '/movies', '#entry-groups .entry-title-link', 'Stress Atlas'],
  ['browse', '/browse?type=movie&sort=popular', '[data-browse-region] .browse-card-title-row a', 'Stress Atlas'],
  ['profile_overview', profile, '.profile-overview', null],
];
const timeout = 8000;
const end = Number(start) + Number(duration) * 1000;
const browser = await chromium.launch({
  executablePath: process.env.K6_BROWSER_EXECUTABLE_PATH,
  args: ['--host-resolver-rules=MAP * ~NOTFOUND, EXCLUDE 127.0.0.1'],
  timeout,
});
try {
  const context = await browser.newContext({ viewport: { width: 1440, height: 900 } });
  await context.addCookies([{ name: 'token', value: user.token, url: origin }]);
  const page = await context.newPage();

  async function navigate([, path, selector, expected]) {
    const started = Date.now();
    const response = await page.goto(origin + path, { waitUntil: 'commit', timeout });
    if (!response?.ok() || new URL(response.url()).pathname !== path.split('?')[0]) {
      throw new Error('Unexpected navigation: ' + response?.status() + ' ' + path);
    }
    const ready = await page.waitForFunction(({ selector, expected }) => {
      const element = document.querySelector(selector);
      const bounds = element?.getBoundingClientRect();
      const paint = performance.getEntriesByName('first-contentful-paint')[0];
      if (paint && bounds?.width && bounds.height && bounds.top < innerHeight && bounds.bottom > 0 &&
          element.checkVisibility({ checkOpacity: true, checkVisibilityCSS: true }) &&
          (!expected || element.textContent?.includes(expected))) {
        return { ms: performance.now(), paint_ms: paint.startTime };
      }
    }, { selector, expected }, { timeout: Math.max(1, timeout - (Date.now() - started)) });
    return ready.jsonValue();
  }

  for (const plan of plans) await navigate(plan);
  while (Date.now() < end - timeout) {
    for (const plan of plans) {
      if (Date.now() >= end - timeout) break;
      const journey = plan[0];
      try {
        console.log(JSON.stringify({ journey, ...await navigate(plan) }));
      } catch (error) {
        console.log(JSON.stringify({ journey, error: String(error) }));
      }
    }
    await delay(750);
  }
} finally {
  await browser.close();
}
