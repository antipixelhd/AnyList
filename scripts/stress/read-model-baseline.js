import { browser } from 'k6/browser';
import { SharedArray } from 'k6/data';
import exec from 'k6/execution';
import http from 'k6/http';
import { Counter, Rate, Trend } from 'k6/metrics';
import { sleep } from 'k6';

const origin = 'http://127.0.0.1:57641';
const accounts = new SharedArray('synthetic accounts', () => JSON.parse(open(__ENV.STRESS_FIXTURE)).users);
const media = new SharedArray('screen IDs', () => JSON.parse(open(__ENV.STRESS_FIXTURE)).media);
const users = Number(__ENV.STRESS_VUS);
const seconds = Number(__ENV.STRESS_SECONDS);
const coldStart = Number(__ENV.STRESS_COLD_START);
const probeStart = Number(__ENV.STRESS_PROBE_START);
const home = __ENV.STRESS_HOME_ACTIVITY === '1';
const ledgerArm = __ENV.STRESS_REQUEST_LEDGER_ARM;
const referenceLedger = ledgerArm === 'reference';
const representative = __ENV.STRESS_REPRESENTATIVE === '1';
const journeys = representative ? [
  'profile', 'detail_warm', 'browse', 'profile', 'detail_warm',
  'profile_overview', 'detail_warm', 'browse', 'profile', 'detail_warm',
] : [
  'detail_warm', 'browse', 'detail_warm', 'search', 'detail_warm',
  'profile', 'detail_warm', 'edit', 'detail_warm', 'detail_cold',
  'browse', 'detail_warm', 'search', 'detail_warm', 'profile',
  'detail_warm', 'edit', 'detail_warm', 'search', 'browse',
];
const probeJourneys = home ? ['home'] : representative ? ['detail_warm', 'profile', 'browse', 'profile_overview']
  : ['detail_warm', 'search', 'browse', 'profile', 'edit', 'detail_cold'];
const httpStarted = new Counter('journey_started');
const httpFailed = new Rate('journey_failed');
const httpTime = new Trend('journey_ms', true);
const journeyRequests = new Counter('journey_requests');
const journeyCharacters = new Counter('journey_response_characters');
const browserFailed = new Rate('browser_failed');
const firstContent = new Trend('first_content_ms', true);
const coldComplete = new Trend('cold_complete_ms', true);
const homeNavigation = Object.fromEntries(
  ['ttfb', 'response_end', 'dom_interactive', 'dom_content_loaded', 'activity_frame',
    'first_contentful_paint', 'visible_activity']
    .map(name => [name, new Trend('home_' + name + '_ms', true)]),
);

export const options = {
  scenarios: {
    load: home ? {
      executor: 'constant-arrival-rate', exec: 'loadHome', rate: users, timeUnit: '1s',
      preAllocatedVUs: users, maxVUs: users * 2, duration: seconds + 's', gracefulStop: '20s',
    } : {
      executor: 'constant-vus', exec: 'load', vus: users,
      duration: seconds + 's', gracefulStop: '20s',
    },
    probe: representative ? {
      executor: 'shared-iterations', exec: 'warmProbe', vus: 1, iterations: 1,
      maxDuration: seconds + 's', gracefulStop: '20s', options: { browser: { type: 'chromium' } },
    } : {
      executor: 'constant-vus', exec: 'probe', vus: 1,
      duration: seconds + 's', gracefulStop: '20s', options: { browser: { type: 'chromium' } },
    },
  },
  systemTags: ['scenario', 'status', 'method', 'name'],
  summaryTrendStats: ['count', 'med', 'p(95)', 'max'],
  thresholds: Object.fromEntries(probeJourneys.flatMap(journey => [
    [`journey_started{journey:${journey}}`, ['count>0']],
    [`journey_failed{journey:${journey}}`, ['rate<0.01']],
    [`journey_ms{journey:${journey}}`, ['p(95)>=0']],
    ...(ledgerArm ? [[`journey_requests{journey:${journey}}`, ['count>0']],
      [`journey_response_characters{journey:${journey}}`, ['count>0']]] : []),
    [`browser_failed{journey:${journey}}`, ['rate<0.01']],
    [`first_content_ms{journey:${journey}}`, ['p(95)>0']],
  ])),
};

function requestParams(user, name, body = null) {
  const headers = { Cookie: 'token=' + user.token, Origin: origin, Referer: origin + '/browse' };
  if (body) headers['Content-Type'] = 'application/json';
  return { headers, tags: { name }, timeout: '8s', redirects: 0 };
}

function request(user, name, path, body = null) {
  return http.request(body ? 'PATCH' : 'GET', origin + path, body && JSON.stringify(body), requestParams(user, name, body));
}

function expectedTitle(index) {
  return 'Stress Atlas ' + (8000000 + index);
}

function warmIndex(turn) {
  return Math.floor(turn / journeys.length + turn) % 12;
}

function searchIndex(turn) {
  // Only movies, separate from the detail, edit and browser cold pools.
  return 60 + (turn % 12) + Math.floor((turn % 12) / 4);
}

function listPath(user) {
  return '/user/' + user.username + '/movies';
}

function scriptData(html, id) {
  const contents = html.match(new RegExp(`<script[^>]+id="${id}"[^>]*>([^]*?)</script>`))?.[1];
  return contents ? JSON.parse(contents) : null;
}

function ledgerGet(user, journey, name, path) {
  const response = request(user, name, path);
  ledgerCount(journey, response);
  return response;
}

function ledgerCount(journey, response) {
  journeyRequests.add(1, { journey });
  journeyCharacters.add(response.body?.length ?? 0, { journey });
}

function ledgerBatch(user, journey, calls) {
  if (!calls.length) return [];
  const responses = http.batch(calls.map(([name, path]) => ({
    method: 'GET', url: origin + path, params: requestParams(user, name),
  })));
  responses.forEach(response => ledgerCount(journey, response));
  return responses;
}

function detailLedger(user, journey, index) {
  const id = media[index];
  const page = ledgerGet(user, journey, journey, '/title/' + id);
  if (page.status !== 200 || !page.body.includes(expectedTitle(index))) return false;
  const data = scriptData(page.body, 'media-detail-data');
  if (!data) return false;

  const route = '/api/proxy/tracking/title/' + id;
  const calls = [];
  if (data.heroAvailable && data.previewStatus?.state !== 'ready') calls.push(['detail_preview', route + '/artwork-preview']);
  if (data.heroAvailable && (data.backgroundStatus?.state !== 'ready' ||
      (referenceLedger && !(data.backdropDesktop || data.backdropMobile)))) {
    calls.push(['detail_background', route + '/background']);
  }
  if (data.backgroundAvailable && (referenceLedger || data.scoresPending)) calls.push(['detail_scores', route + '/scores']);
  if (data.relatedPending) calls.push(['detail_related', route + '/related']);
  if (data.backgroundAvailable && (referenceLedger || data.screenPrimaryPending || data.creditsPending !== false)) {
    calls.push(['detail_people', route + '/people']);
  }
  const responses = ledgerBatch(user, journey, calls);
  if (responses.some(response => response.status !== 200)) return false;
  if (!referenceLedger) return true;

  const people = responses[calls.findIndex(([name]) => name === 'detail_people')]?.json();
  const status = people?.character_status;
  const pending = status && !status.error && (status.pending || ['pending', 'deferred', 'partial'].includes(status.state));
  return !pending || ledgerGet(user, journey, 'detail_characters', route + '/people?characters=true').status === 200;
}

let facetsReady = false;
function browseLedger(user, journey, search) {
  const query = '&sort=popular' + (search ? '&q=' + encodeURIComponent(search) : '');
  if (ledgerGet(user, journey, journey + '_shell', '/browse?type=movie' + query).status !== 200) return false;

  const route = '/api/proxy/tracking/browse';
  const request = 'media_type=movie&region=US' + query + '&page=1' + (search && !referenceLedger ? '&window_target=24' : '');
  const resultCall = [journey, route + '?' + request];
  const calls = facetsReady ? [resultCall] : [resultCall, ['browse_facets', route + '/facets?media_type=movie&region=US']];
  const [first, facets] = ledgerBatch(user, journey, calls);
  if (facets?.status === 200) facetsReady = true;
  if (first.status !== 200 || (facets && !facetsReady)) return false;
  let page = first.json();
  let nextQuery = request;
  if (search && !page.results.length && !page.has_more && !page.notice && !page.verification_pending) {
    nextQuery += '&unfiltered=true';
    const expanded = ledgerGet(user, journey, 'search_expanded', route + '?' + nextQuery);
    if (expanded.status !== 200) return false;
    page = expanded.json();
  }
  const rows = new Map(page.results.map(row => [row.id ?? row.tmdb_id, row]));
  for (let count = 0; !page.windowed && page.has_more && rows.size < 24 && count < 5; count++) {
    const pageQuery = nextQuery.replace('&page=1', '&page=' + (page.page + 1));
    const cursor = page.cursor ? '&cursor=' + encodeURIComponent(page.cursor) : '';
    const source = page.source ? '&source=' + encodeURIComponent(page.source) : '';
    const extra = ledgerGet(user, journey, 'browse_continuation', route + '?' + pageQuery + cursor + source);
    if (extra.status !== 200) return false;
    page = extra.json();
    page.results.forEach(row => rows.set(row.id ?? row.tmdb_id, row));
  }
  return [...rows.values()].some(row => search ? row.title === search : row.title?.startsWith('Stress Atlas'));
}

function exercise(user, journey, turn) {
  const proxy = '/api/proxy/tracking';
  if (journey === 'detail_warm' || journey === 'detail_cold') {
    const index = journey === 'detail_cold' ? coldStart + Math.floor(turn / journeys.length) : warmIndex(turn);
    if (journey === 'detail_cold' && index >= probeStart) throw new Error('HTTP cold pool exhausted');
    if (ledgerArm) return detailLedger(user, journey, index);
    const id = media[index];
    const page = request(user, journey, '/title/' + id);
    if (page.status !== 200 || !page.body.includes(expectedTitle(index))) return false;
    const people = request(user, 'detail_people', proxy + '/title/' + id + '/people');
    return people.status === 200 && people.json() !== null;
  }
  if (journey === 'browse' || journey === 'search') {
    const search = journey === 'search' ? expectedTitle(searchIndex(turn)) : '';
    if (ledgerArm) return browseLedger(user, journey, search);
    const query = '&sort=popular' + (search ? '&q=' + encodeURIComponent(search) : '');
    if (request(user, journey + '_shell', '/browse?type=movie' + query).status !== 200) return false;
    const response = request(user, journey, proxy + '/browse?media_type=movie&region=US' + query);
    return response.status === 200 && response.json('results').some(row =>
      search ? row.title === search : row.title?.startsWith('Stress Atlas'));
  }
  if (journey === 'profile') {
    const response = request(user, journey, listPath(user));
    if (ledgerArm) ledgerCount(journey, response);
    if (response.status !== 200 || !/data-list-title-label>Stress Atlas /.test(response.body)) return false;
    if (!referenceLedger) return true;

    const list = scriptData(response.body, 'virtual-list-page');
    if (!list) return false;
    const base = proxy + '/profile/' + user.username + '/movie';
    const calls = [['profile_index', base + '/index']];
    if (list.total > 100) calls.push(['profile_window', base + '/list?limit=100&offset=100&grouped=true']);
    return ledgerBatch(user, journey, calls).every(response => response.status === 200);
  }
  if (journey === 'profile_overview') {
    const response = ledgerGet(user, journey, journey, '/user/' + user.username);
    return response.status === 200 && response.body.includes('profile-overview');
  }
  const index = 5000 + (exec.vu.idInTest * 13 % 1000);
  const notes = 'Baseline edit ' + turn;
  const response = request(user, journey, proxy + '/entry/' + media[index], {
    notes, manual_score: 7.5, status: 'planning',
  });
  if (ledgerArm) ledgerCount(journey, response);
  return response.status === 200 && response.json('notes') === notes;
}

export function load() {
  if (representative && exec.vu.iterationInScenario === 0) sleep((exec.vu.idInTest % 17) / 5);
  const turn = exec.scenario.iterationInTest;
  const journey = journeys[turn % journeys.length];
  const tags = { journey };
  const user = accounts[exec.vu.idInTest - 1];
  const started = Date.now();
  httpStarted.add(1, tags);
  let success = false;
  try {
    success = exercise(user, journey, turn);
  } finally {
    httpTime.add(Date.now() - started, tags);
    httpFailed.add(!success, tags);
    sleep(3.5);
  }
}

export async function warmProbe() {
  const user = accounts[accounts.length - 1];
  const context = await browser.newContext({ viewport: { width: 1440, height: 900 } });
  const page = await context.newPage();
  const plans = [
    ['detail_warm', '/title/' + media[0], '[data-media-detail] .detail-heading h1', expectedTitle(0)],
    ['profile', listPath(user), '#entry-groups .entry-title-link', 'Stress Atlas'],
    ['browse', '/browse?type=movie&sort=popular', '[data-browse-region] .browse-card-title-row a', 'Stress Atlas'],
    ['profile_overview', '/user/' + user.username, '.profile-overview', null],
  ];
  const navigate = async ([, path, selector, expected]) => {
    const response = await page.goto(origin + path, { waitUntil: 'domcontentloaded', timeout: 8000 });
    const status = response?.status();
    const actual = await page.evaluate(() => location.pathname);
    if (actual !== path.split('?')[0] || (status && status !== 200 && status !== 304)) {
      throw new Error(`Navigation ${path} reached ${actual}, HTTP ${status ?? 'cached'}`);
    }
    const visible = page.locator(selector).nth(0);
    await visible.waitFor({ state: 'visible', timeout: 8000 });
    if (expected && !(await visible.textContent()).includes(expected)) throw new Error('Wrong visible content');
  };
  try {
    await context.addCookies([{ name: 'token', value: user.token, url: origin }]);
    await page.route(/^https:\/\//, route => route.abort());
    for (const plan of plans) await navigate(plan);
    const ends = exec.scenario.startTime + seconds * 1000;
    while (Date.now() < ends - 8000) {
      for (const plan of plans) {
        const tags = { journey: plan[0] };
        const started = Date.now();
        let success = false;
        try {
          await navigate(plan);
          firstContent.add(Date.now() - started, tags);
          success = true;
        } catch (error) {
          console.warn(plan[0] + ': ' + String(error));
        } finally {
          browserFailed.add(!success, tags);
        }
      }
      await new Promise(resolve => setTimeout(resolve, 750));
    }
  } finally {
    await page.close();
    await context.close();
  }
}

export function loadHome() {
  const tags = { journey: 'home' };
  const user = accounts[exec.scenario.iterationInTest % users];
  const started = Date.now();
  httpStarted.add(1, tags);
  const page = request(user, 'home', '/home');
  httpTime.add(Date.now() - started, tags);
  httpFailed.add(page.status !== 200 || !/<article\b[^>]*data-activity-key=/.test(page.body || ''), tags);
}

export async function probe() {
  const turn = exec.scenario.iterationInTest;
  const journey = probeJourneys[turn % probeJourneys.length];
  const user = accounts[accounts.length - 1];
  const page = await browser.newPage();
  const context = page.context();
  const tags = { journey };
  let success = false;
  try {
    await context.addCookies([{ name: 'token', value: user.token, url: origin }]);
    // The local lab uses plain HTTP. Fail synthetic CDN requests immediately
    // so DNS retries outside the namespace never affect the timed browser work.
    await page.route(/^https:\/\//, async (route) => route.abort());
    let path, selector, expected;
    if (journey === 'home') {
      path = '/home';
      selector = '[data-activity-feed] [data-activity-key]';
      await context.addInitScript(`
        requestAnimationFrame(function sample() {
          const card = document.querySelector('[data-activity-feed] [data-activity-key]');
          const bounds = card?.getBoundingClientRect();
          if (bounds?.width && bounds.height && bounds.top < innerHeight && bounds.bottom > 0 &&
              card.checkVisibility({checkOpacity: true, checkVisibilityCSS: true})) {
            window.homeActivityFrame = performance.now();
          } else {
            requestAnimationFrame(sample);
          }
        });
      `);
    } else if (journey === 'detail_warm' || journey === 'detail_cold') {
      const index = journey === 'detail_cold' ? probeStart + Math.floor(turn / probeJourneys.length) : warmIndex(turn);
      if (journey === 'detail_cold' && index >= probeStart + 32) throw new Error('Browser cold pool exhausted');
      path = '/title/' + media[index];
      selector = '[data-media-detail] .detail-heading h1';
      expected = expectedTitle(index);
    } else if (journey === 'profile' || journey === 'edit') {
      path = listPath(user);
      selector = '#entry-groups .entry-title-link';
    } else {
      const search = journey === 'search' ? expectedTitle(searchIndex(turn)) : '';
      path = '/browse?type=movie&sort=popular' + (search ? '&q=' + encodeURIComponent(search) : '');
      selector = '[data-browse-region] .browse-card-title-row a';
      expected = search || 'Stress Atlas';
    }
    let started = Date.now();
    const response = await page.goto(origin + path, { waitUntil: 'domcontentloaded', timeout: 8000 });
    if (!response || response.status() !== 200) throw new Error('Navigation failed');
    const content = page.locator(selector).nth(0);
    await content.waitFor({ state: 'visible', timeout: 8000 });
    if (expected && !(await content.textContent()).includes(expected)) throw new Error('Wrong visible content');
    if (journey === 'edit') {
      started = Date.now();
      await page.locator('#entry-groups [data-edit-entry]').nth(0).click({ timeout: 8000 });
      await page.locator('#tracking-editor[open] textarea[name="notes"]').waitFor({ state: 'visible', timeout: 8000 });
    }
    firstContent.add(Date.now() - started, tags);
    if (journey === 'home') {
      const timing = await page.evaluate(() => {
        const nav = performance.getEntriesByType('navigation')[0];
        const paint = performance.getEntriesByName('first-contentful-paint')[0]?.startTime;
        const frame = window.homeActivityFrame;
        const initiallyHidden = performance.getEntriesByType('visibility-state')[0]?.name === 'hidden';
        if (initiallyHidden) throw new Error('Home browser probe began in a background tab');
        return {
          ttfb: nav.responseStart, response_end: nav.responseEnd, dom_interactive: nav.domInteractive,
          dom_content_loaded: nav.domContentLoadedEventEnd, activity_frame: frame,
          first_contentful_paint: paint, visible_activity: frame && paint ? Math.max(frame, paint) : null,
        };
      });
      for (const [phase, ms] of Object.entries(timing)) {
        if (ms > 0) homeNavigation[phase].add(ms);
      }
    }
    if (journey === 'detail_cold') {
      await page.locator('#detail-synopsis:not([aria-busy="true"])').waitFor({ state: 'visible', timeout: 8000 });
      await page.locator('[data-credit-preview] .detail-person-skeleton').nth(0).waitFor({ state: 'hidden', timeout: 8000 });
      coldComplete.add(Date.now() - started);
    }
    success = true;
  } catch (error) {
    console.warn(journey + ': ' + String(error));
  } finally {
    browserFailed.add(!success, tags);
    await page.close();
    sleep(0.5);
  }
}

export function handleSummary(data) {
  return { [__ENV.STRESS_K6_SUMMARY]: JSON.stringify(data) };
}
