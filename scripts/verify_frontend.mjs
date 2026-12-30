#!/usr/bin/env node
/**
 * Universal real-route frontend verification.
 *
 * This connects to an already isolated agent-browser session. It never starts
 * a server, creates credentials, or writes to an application database.
 *
 * Examples:
 *   node scripts/verify_frontend.mjs --dry-run
 *   node scripts/verify_frontend.mjs --family browse --cdp-file .venv/cdp.txt
 *   node scripts/verify_frontend.mjs --url /user/example --origin https://beta.anylist.win --cdp-file .venv/cdp.txt
 */
import {checkBrowseHistory} from './frontend-verification/browse-history.mjs';
import fs from 'node:fs/promises';
import path from 'node:path';
import {fileURLToPath} from 'node:url';
import {connectToCdp, sleep} from './frontend-verification/cdp.mjs';
import {FRONTEND_VERIFICATION_FAMILIES, resolveFamilyRoutes} from './frontend-verification/manifest.mjs';
import {parseWidths, summarize, writeJson} from './frontend-verification/report.mjs';
import {runWithConcurrency} from './frontend-verification/concurrency.mjs';

const root = path.resolve(path.dirname(fileURLToPath(import.meta.url)), '..');
const args = process.argv.slice(2);
const values = new Map();
const urls = [];
const booleanFlags = new Set(['--dry-run','--browse-history']);
for (let index = 0; index < args.length; index += 1) {
  const arg = args[index];
  if (arg === '--url') urls.push(args[++index]);
  else if (booleanFlags.has(arg)) values.set(arg, true);
  else if (arg.startsWith('--')) values.set(arg, args[++index]);
  else throw new Error(`Unknown argument ${arg}`);
}
const has = name => args.includes(name);
const familyName = values.get('--family') || 'browse';
const widths = parseWidths(values.get('--widths'));
const output = path.resolve(values.get('--output') || '.venv/frontend-verification.json');
const screenshotsDir = path.resolve(values.get('--screenshots-dir') || '.venv/frontend-verification-screenshots');
const origin = values.get('--origin') || process.env.ANYLIST_VERIFY_ORIGIN || '';
const dryRun = has('--dry-run');
const requestedConcurrency = values.get('--concurrency');
const concurrency = requestedConcurrency === undefined ? 1 : Number(requestedConcurrency);
if (!Number.isInteger(concurrency) || concurrency < 1) throw new Error('--concurrency must be a positive integer.');

function familyRoutes() {
  if (urls.length) return urls;
  if (familyName === 'all') return Object.keys(FRONTEND_VERIFICATION_FAMILIES).flatMap(name =>
    resolveFamilyRoutes(name).map(route => ({route, family: name})));
  return resolveFamilyRoutes(familyName).map(route => ({route, family: familyName}));
}

function absoluteUrl(route) {
  if (/^https?:\/\//i.test(route)) return route;
  if (!origin) throw new Error('An absolute --origin or ANYLIST_VERIFY_ORIGIN is required for relative routes.');
  return new URL(route, origin).href;
}

function readyExpression(selectors) {
  return `document.readyState === 'complete' && (${selectors.map(selector => `document.querySelector(${JSON.stringify(selector)})`).join(' || ')})`;
}

function checksForCase({family, route, width, screenshot, state, errors, networkFailures}) {
  const checks = [];
  const add = (name, passed, details = {}) => checks.push({name, status: passed ? 'passed' : 'failed', ...details});
  add('document-ready', state.readyState === 'complete', {readyState: state.readyState});
  add('no-horizontal-overflow', !state.horizontalOverflow, {scrollWidth: state.scrollWidth, viewportWidth: width});
  add('no-broken-images', state.brokenImages === 0, {brokenImages: state.brokenImages});
  add('unique-element-ids', state.duplicateIds === 0, {duplicateIds: state.duplicateIds});
  add('no-runtime-errors', errors.length === 0, {errors});
  add('no-network-failures', networkFailures.length === 0, {networkFailures});
  checks.push({name: 'font-status', status: state.fontStatus === 'loaded' ? 'passed' : 'failed', fontStatus: state.fontStatus});
  return {family, route, width, screenshot, checks, state, errors, networkFailures};
}

async function main() {
  const routes = familyRoutes();
  if (!routes.length) {
    if (dryRun) {
      const report = {tool: 'anylist-frontend-verification', mode: 'dry-run', summary: {status: 'skipped'}, routes: [], reason: `No route configured for ${familyName}`};
      await writeJson(output, report);
      console.log(JSON.stringify(report, null, 2));
      return;
    }
    throw new Error(`No route configured for ${familyName}. Set the matching ANYLIST_VERIFY_*_PATH variable or use --url.`);
  }
  const plan = {tool: 'anylist-frontend-verification', mode: dryRun ? 'dry-run' : 'browser', family: familyName, origin: origin || null,
    widths, routes, concurrency, output, screenshotsDir, checks: ['document-ready', 'no-horizontal-overflow', 'no-broken-images', 'unique-element-ids', 'no-runtime-errors', 'no-network-failures', 'font-status']};
  if (dryRun) {
    const report = {...plan, summary: {status: 'planned', cases: routes.length * widths.length}};
    await writeJson(output, report);
    console.log(JSON.stringify(report, null, 2));
    return;
  }
  if (!values.get('--cdp-file')) throw new Error('--cdp-file is required unless --dry-run is used.');
  await fs.mkdir(screenshotsDir, {recursive: true});
  const browser = await connectToCdp(values.get('--cdp-file'));
  const cases = routes.flatMap(item => widths.map(viewport => ({item, viewport})));
  try {
    const results = await runWithConcurrency(cases, concurrency, async ({item, viewport}, index) => {
      const page = index === 0 ? browser.page : await browser.createPage();
      try {
        await page.call('Runtime.enable');
        await page.call('Page.enable');
        await page.call('Network.enable');
        await page.call('Log.enable');
        await page.call('Page.addScriptToEvaluateOnNewDocument', {source: `
          window.__anylistVerify = {errors: [], networkFailures: []};
          addEventListener('error', event => { if (event.message) __anylistVerify.errors.push(event.message); });
          addEventListener('unhandledrejection', event => __anylistVerify.errors.push(String(event.reason)));
        `});
        const url = absoluteUrl(item.route || item);
        const family = item.family || familyName;
        const familyConfig = FRONTEND_VERIFICATION_FAMILIES[family] || {readySelectors: ['main']};
        const id = `${family}-${viewport.width}x${viewport.height}-${index + 1}`;
        page.events.length = 0;
        await page.call('Emulation.setDeviceMetricsOverride', {...viewport, deviceScaleFactor: 1, mobile: viewport.width < 650});
        await page.call('Page.navigate', {url});
        await page.waitFor(readyExpression(familyConfig.readySelectors));
        await sleep(100);
        const state = await page.evaluate(`({
          build: document.querySelector('meta[name=anylist-build]')?.content,
          anonymous: document.body.dataset.cacheUser === 'anonymous',
          readyState: document.readyState,
          scrollWidth: document.documentElement.scrollWidth,
          horizontalOverflow: document.documentElement.scrollWidth > innerWidth + 1,
          // Empty image placeholders are intentional during progressive browse
          // hydration. Only count an image once it has a requestable source.
          brokenImages: [...document.images].filter(image => image.complete && (image.currentSrc || image.src) && image.naturalWidth === 0).length,
          duplicateIds: [...document.querySelectorAll('[id]')].map(node => node.id).filter((id, index, ids) => ids.indexOf(id) !== index).length,
          fontStatus: document.fonts?.status || 'unknown',
          title: document.title,
          path: location.pathname,
        })`);
        const screenshot = path.join(screenshotsDir, `${id}.png`);
        const image = await page.call('Page.captureScreenshot', {format: 'png', fromSurface: true});
        await fs.writeFile(screenshot, Buffer.from(image.data, 'base64'));
        const traversal = has('--browse-history') && family === 'browse' && viewport.width >= 650
          ? await checkBrowseHistory(page) : null;
        const injected = await page.evaluate('({errors: window.__anylistVerify?.errors || []})');
        const networkFailures = page.events.filter(event => event.method === 'Network.loadingFailed' && event.params?.errorText !== 'net::ERR_ABORTED').map(event => ({url: event.params?.url, errorText: event.params?.errorText}));
        const errors = [...(injected.errors || [])];
        for (const {method,params} of page.events) {
          if (method === 'Runtime.exceptionThrown') errors.push(params.exceptionDetails.text);
          if (method !== 'Log.entryAdded') continue;
          const {text, url} = params.entry;
          if (text.includes('Content Security Policy directive') && text.includes('report-only')) continue;
          if (text.includes('preload') && text.includes('not used')) continue;
          if (state.anonymous && url === new URL('/api/proxy/tracking/notifications', absoluteUrl(item.route || item)).href
              && text.includes('Failed to load resource') && text.includes('401')) continue;
          errors.push(text);
        }
        const result = checksForCase({family, route: item.route || item, width: viewport.width, screenshot, state, errors, networkFailures});
        if (traversal) result.checks.push(traversal);
        return result;
      } finally {
        if (index !== 0) await page.close();
      }
    });
    const report = {...plan, generatedAt: new Date().toISOString(), results, summary: summarize(results)};
    await writeJson(output, report);
    console.log(JSON.stringify(report.summary, null, 2));
    if (report.summary.status === 'failed') process.exitCode = 1;
  } finally {
    await browser.close();
  }
}

main().catch(error => { console.error(`Frontend verification failed: ${error.message}`); process.exitCode = 1; });
