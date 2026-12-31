import {sleep} from './cdp.mjs';

// Exercise actual browser entries. A matching address alone can still leave
// the previous panel or an indefinitely loading skeleton on screen.
export async function checkBrowseHistory(page) {
  const steps = [];
  const read = `(() => {
    const root = document.querySelector('[data-browse-page]:not([hidden])');
    const region = root?.querySelector('[data-browse-region]');
    const sections = root?.querySelector('[data-browse-sections]');
    const overview = sections?.hidden === false;
    const container = overview ? sections : root?.querySelector('[data-browse-results]');
    return {
      url: location.pathname + location.search, y: scrollY,
      tab: root?.querySelector('[data-browse-type][aria-current]')?.dataset.browseType,
      sort: root?.querySelector('[data-browse-sort]')?.value, overview,
      ready: !root?.hasAttribute('data-browse-waiting') && root?.dataset.browseTab === root?.querySelector('[data-browse-type][aria-current]')?.dataset.browseType && !!root?.hasAttribute('data-enhanced') && region?.getAttribute('aria-busy') === 'false'
        && !region.querySelector('[data-browse-skeleton]:not([hidden])')
        && !region.querySelector('[data-browse-sections]:not([hidden]) [data-game-shelf][aria-busy=true]'),
      cards: container?.hidden ? 0 : container?.querySelectorAll('[data-browse-card]').length,
    };
  })()`;
  async function visit(tab, sort, action, y, expected) {
    if (action) await page.evaluate(action);
    const matches = `(s => s.ready && s.cards > 0 && s.tab === '${tab}' && s.sort === '${sort}' && s.overview === ${sort === 'all'})(${read})`;
    await page.waitFor(matches, 12000);
    if (y) await sleep(350);
    if (y) await page.evaluate(`scrollTo(0,${y})`);
    await sleep(500);
    const state = await page.evaluate(read);
    steps.push(state);
    if (!await page.evaluate(matches) || Math.abs(state.y - (expected?.y ?? y)) > 2 ||
        (expected && (expected.url !== state.url || state.cards < expected.cards))) {
      throw new Error('Browse position, URL or results changed');
    }
    return state;
  }
  try {
    const movies = await visit('movie','all',null,320);
    const games = await visit('game','all',`document.querySelector('[data-browse-type=game]').click()`,600);
    const newest = await visit('game','newest',`document.querySelector('[data-game-view-all=newest]').click()`,850);
    const rated = await visit('game','score',`(() => {
      const sort = document.querySelector('[data-browse-page]:not([hidden]) [data-browse-results-sort]');
      sort.value = 'score';
      sort.dispatchEvent(new Event('change', {bubbles:true}));
    })()`,440);
    for (const target of [newest, games, movies]) await visit(target.tab,target.sort,'history.back()',0,target);
    for (const target of [games, newest, rated]) await visit(target.tab,target.sort,'history.forward()',0,target);
    return {name:'browse-history',status:'passed',steps};
  } catch (error) {
    return {name:'browse-history',status:'failed',message:error.message,steps,current:await page.evaluate(read)};
  }
}

