import {defaultGameCategories} from '../lib/list-categories';
import {setupScoreSteppers} from '../lib/scoreStepper';
import {applyResponsiveArtwork} from '../lib/responsive-artwork';
import {formatDate} from '../lib/date-time';
import {toastStore} from '../lib/toasts';

type Game = {work_id: number; title: string; status: string; score: number | null; total_seconds: number | null;
  completion_seconds?: number | null; start_date: string | null; finish_date: string | null;
  image_url: string | null; existing: boolean;
  source_status?: 'retired' | null};
type IgnoredGame = {title: string; reason: string; image_url: string | null};
type Summary = {games: Game[]; ignored: IgnoredGame[]};
const endpoint = '/api/proxy/tracking/games/import/backloggd';
const categories = defaultGameCategories().categories;
const hourFormat = new Intl.NumberFormat(undefined, {maximumFractionDigits: 1, style: 'unit', unit: 'hour'});
const updateFields = [
  ['completion_seconds', 'First completion'],
  ['total_seconds', 'Playtime'],
  ['start_date', 'Start date'],
  ['finish_date', 'Finish date'],
  ['score', 'Score'],
] as const;
const updateCategory = (game: Game) => updateFields.findIndex(([field]) => game[field] != null);

export function mountBackloggdImport(root: HTMLElement) {
  const lifecycle = new AbortController();
  const {signal} = lifecycle;
  const disclosure = root.querySelector<HTMLDetailsElement>('.backloggd-disclosure')!;
  const trigger = disclosure.querySelector('summary')!;
  const zone = root.querySelector<HTMLButtonElement>('[data-backloggd-upload]')!;
  const fileInput = root.querySelector<HTMLInputElement>('[data-backloggd-file]')!;
  const loading = root.querySelector<HTMLElement>('[data-game-import-loading]')!;
  const message = root.querySelector<HTMLElement>('[data-backloggd-error]')!;
  const form = root.querySelector<HTMLFormElement>('[data-backloggd-review]')!;
  const heading = root.querySelector<HTMLElement>('[data-backloggd-heading]')!;
  const groups = root.querySelector<HTMLElement>('[data-backloggd-groups]')!;
  const reset = root.querySelector<HTMLButtonElement>('[data-backloggd-reset]')!;
  const save = root.querySelector<HTMLButtonElement>('[data-backloggd-save]')!;
  const groupTemplate = root.querySelector<HTMLTemplateElement>('[data-backloggd-group-template]')!;
  const retiredTemplate = root.querySelector<HTMLTemplateElement>('[data-backloggd-retired-template]')!;
  const scoreTemplate = root.querySelector<HTMLTemplateElement>('[data-backloggd-score-template]')!;
  let reviewBindings: AbortController | undefined;
  let summary: Summary | undefined;
  let busy = false;

  function report(text = '') {
    message.textContent = text;
    message.hidden = !text;
  }

  function resetReview() {
    summary = undefined;
    reviewBindings?.abort();
    groups.replaceChildren();
    form.hidden = true;
    zone.hidden = false;
    report();
  }

  async function post(path: string, body: BodyInit): Promise<Summary> {
    const response = await fetch(path, {method: 'POST', signal, body, headers: {'Content-Type': 'application/json'}});
    const payload = await response.json().catch(() => null);
    if (!response.ok) {
      throw new Error(typeof payload?.detail === 'string' ? payload.detail : 'Backloggd import is unavailable. Try again.');
    }
    return payload as Summary;
  }

  function addGroup(label: string, count: number, container = groups) {
    const group = groupTemplate.content.firstElementChild!.cloneNode(true) as HTMLDetailsElement;
    const trigger = group.querySelector('summary')!;
    trigger.querySelector('[data-label]')!.textContent = label;
    const countNode = trigger.querySelector('[data-count]')!;
    countNode.textContent = String(count);
    container.append(group);
    return {group, list: group.querySelector('ul')!, countNode};
  }

  function addPoster(row: HTMLElement, imageUrl: string | null) {
    const slot = document.createElement('span');
    slot.className = 'backloggd-poster';
    slot.setAttribute('aria-hidden', 'true');
    if (imageUrl) slot.dataset.poster = imageUrl;
    row.prepend(slot);
  }

  function loadPosters(group: HTMLElement) {
    for (const slot of group.querySelectorAll<HTMLElement>('[data-poster]')) {
      const img = document.createElement('img');
      img.alt = '';
      img.width = 44;
      img.height = 60;
      img.loading = 'lazy';
      img.decoding = 'async';
      img.addEventListener('error', () => img.remove(), {once: true});
      applyResponsiveArtwork(img, slot.dataset.poster, {size: 'w92'});
      slot.append(img);
      delete slot.dataset.poster;
    }
  }

  groups.addEventListener('toggle', event => {
    const group = event.target;
    if (group instanceof HTMLDetailsElement && group.open) loadPosters(group);
  }, {capture: true, signal});

  function setDetails(detail: HTMLElement, values: string[]) {
    detail.replaceChildren(...values.map(value => {
      const item = document.createElement('span');
      item.textContent = value;
      return item;
    }));
    detail.hidden = values.length === 0;
  }

  function appendTitle(list: HTMLElement, game: {title: string; image_url: string | null}, values: string[] = []) {
    const row = document.createElement('li');
    const text = document.createElement('span');
    text.textContent = game.title;
    const detail = document.createElement('small');
    setDetails(detail, values);
    text.append(detail);
    row.append(text);
    addPoster(row, game.image_url);
    list.append(row);
    return detail;
  }

  function detailsFor(game: Game, score = game.score) {
    return updateFields.flatMap(([field, label]) => {
      if (field === 'score' && !game.existing) return [];
      const value = field === 'score' ? score : game[field];
      if (value == null) return [];
      const formatted = typeof value === 'string' ? formatDate(value)
        : field === 'score' ? `${value} / 10` : hourFormat.format(value / 3600);
      return [`${label} ${formatted}`];
    });
  }

  function addRetiredGroup(games: Game[], container: HTMLElement, signal: AbortSignal) {
    const row = retiredTemplate.content.firstElementChild!.cloneNode(true) as HTMLElement;
    const list = row.querySelector('ul')!;
    const toggle = row.querySelector<HTMLButtonElement>('.backloggd-retired-toggle')!;
    toggle.querySelector('[data-count]')!.textContent = String(games.length);
    toggle.setAttribute('aria-label', `Retired games: ${games.length}`);
    toggle.addEventListener('click', () => {
      list.hidden = !list.hidden;
      toggle.setAttribute('aria-expanded', String(!list.hidden));
      if (!list.hidden) loadPosters(list);
    }, {signal});
    for (const game of games) appendTitle(list, game, detailsFor(game));
    const warning = row.querySelector<HTMLElement>('.backloggd-warning')!;
    const button = warning.querySelector('button')!;
    const help = warning.querySelector<HTMLElement>('[popover]')!;
    if (typeof help.showPopover === 'function') {
      warning.addEventListener('pointerenter', event => {
        if (event.pointerType !== 'touch') help.showPopover();
      }, {signal});
      warning.addEventListener('pointerleave', () => {
        if (!button.matches(':focus-visible')) help.hidePopover();
      }, {signal});
      button.addEventListener('focus', () => {
        if (button.matches(':focus-visible')) help.showPopover();
      }, {signal});
      button.addEventListener('blur', () => {
        if (!warning.matches(':hover')) help.hidePopover();
      }, {signal});
      help.addEventListener('toggle', () => {
        button.setAttribute('aria-expanded', String(help.matches(':popover-open')));
      }, {signal});
    } else {
      button.title = help.textContent!.trim();
    }
    container.append(row);
  }

  function renderReview(result: Summary) {
    summary = result;
    const {games, ignored} = result;
    reviewBindings?.abort();
    reviewBindings = new AbortController();
    groups.replaceChildren();
    const number = games.length;
    const gameCount = `${number} ${number === 1 ? 'game' : 'games'}`;
    const updates = games.filter(game => game.existing);
    heading.textContent = number ? `${gameCount} ready to import` : 'No games ready to import';
    const additions = games.filter(game => !game.existing);
    if (additions.length) {
      const section = document.createElement('section');
      section.className = 'backloggd-additions';
      const title = document.createElement('h4');
      title.textContent = 'New games';
      section.append(title);
      for (const category of categories) {
        const matches = additions.filter(game => !game.source_status && game.status === category.id);
        if (!matches.length) continue;
        const {list} = addGroup(category.label, matches.length, section);
        for (const game of matches) appendTitle(list, game, detailsFor(game));
      }
      const retired = additions.filter(game => game.source_status === 'retired');
      if (retired.length) addRetiredGroup(retired, section, reviewBindings.signal);
      groups.append(section);
    }
    const updateDetails = new Map<number, {game: Game; detail: HTMLElement}>();
    if (updates.length) {
      const {group, list} = addGroup('Existing games to update', updates.length);
      group.classList.add('backloggd-updates');
      updates.sort((a, b) => updateCategory(a) - updateCategory(b) || a.title.localeCompare(b.title));
      for (const game of updates) {
        const detail = appendTitle(list, game, detailsFor(game));
        if (game.score != null) updateDetails.set(game.work_id, {game, detail});
      }
    }
    const rated = games.filter(game => game.score !== null);
    const scores = rated.length ? addGroup('Review scores', rated.length) : null;
    scores?.group.classList.add('backloggd-scores');
    if (scores) for (const game of rated) {
      const row = scoreTemplate.content.firstElementChild!.cloneNode(true) as HTMLElement;
      const input = row.querySelector('input')!;
      input.id = `backloggd-score-${game.work_id}`;
      input.setAttribute('aria-label', `Score for ${game.title}`);
      input.value = String(game.score);
      input.dataset.workId = String(game.work_id);
      const label = row.querySelector('label')!;
      label.htmlFor = input.id;
      label.textContent = game.title;
      addPoster(row, game.image_url);
      scores.list.append(row);
    }
    if (ignored.length) {
      const {group, list} = addGroup('Ignored games', ignored.length);
      group.classList.add('backloggd-ignored');
      for (const game of ignored) appendTitle(list, game, [game.reason]);
    }
    if (scores) {
      const inputs = [...scores.list.querySelectorAll<HTMLInputElement>('input')];
      scores.list.addEventListener('input', event => {
        scores.countNode.textContent = String(inputs.filter(input => input.validity.valid && input.valueAsNumber > 0).length);
        const input = event.target as HTMLInputElement;
        const update = updateDetails.get(Number(input.dataset.workId));
        if (update && input.validity.valid) {
          setDetails(update.detail, detailsFor(update.game, input.valueAsNumber || null));
        }
      }, {signal: reviewBindings.signal});
      setupScoreSteppers(scores.list, reviewBindings.signal);
    }
    zone.hidden = true;
    form.hidden = false;
    save.hidden = !number;
    save.textContent = `Import ${gameCount}`;
    heading.focus({preventScroll: true});
  }

  async function preview(file: File) {
    if (busy) return;
    report();
    if (!file.name.toLowerCase().endsWith('.json')) return report('Choose a Toolkittd JSON file.');
    if (file.size > 5 * 1024 * 1024) return report('Choose a JSON file up to 5 MB.');
    busy = true;
    zone.disabled = true;
    zone.hidden = true;
    loading.hidden = false;
    try {
      const result = await post(`${endpoint}/preview`, file);
      if (!signal.aborted) renderReview(result);
    } catch (error) {
      if (!signal.aborted) {
        report((error as Error).message);
        zone.hidden = false;
        zone.disabled = false;
        zone.focus({preventScroll: true});
      }
    } finally {
      loading.hidden = true;
      zone.disabled = false;
      busy = false;
    }
  }

  zone.addEventListener('click', () => fileInput.click(), {signal});
  fileInput.addEventListener('change', () => {
    const file = fileInput.files?.[0];
    fileInput.value = '';
    if (file) void preview(file);
  }, {signal});
  zone.addEventListener('dragover', event => {
    event.preventDefault();
    zone.dataset.drag = 'true';
  }, {signal});
  zone.addEventListener('dragleave', () => delete zone.dataset.drag, {signal});
  zone.addEventListener('drop', event => {
    event.preventDefault();
    delete zone.dataset.drag;
    const files = event.dataTransfer?.files;
    if (files?.length === 1) void preview(files[0]);
    else if (files?.length) report('Choose one Backloggd JSON file at a time.');
  }, {signal});
  reset.addEventListener('click', () => {
    resetReview();
    zone.focus();
  }, {signal});
  form.addEventListener('submit', async event => {
    event.preventDefault();
    if (busy || !summary || save.hidden) return;
    report();
    const inputs = [...groups.querySelectorAll<HTMLInputElement>('input[data-work-id]')];
    const invalid = inputs.find(input => !input.validity.valid);
    if (invalid) {
      invalid.closest('details')!.open = true;
      invalid.reportValidity();
      return;
    }
    const scores = new Map(inputs.map(input => [Number(input.dataset.workId), input.valueAsNumber || null]));
    const retiredStatus = groups.querySelector<HTMLSelectElement>('#backloggd-retired-status');
    const games = summary.games.map(({work_id, status, source_status, total_seconds, completion_seconds, start_date, finish_date, existing}) => ({
      work_id, status: source_status === 'retired' ? retiredStatus?.value || status : status,
      total_seconds, completion_seconds, start_date, finish_date, existing, score: scores.get(work_id) ?? null,
    }));
    busy = true;
    save.disabled = reset.disabled = true;
    if (retiredStatus) retiredStatus.disabled = true;
    for (const input of inputs) input.disabled = true;
    save.textContent = 'Importing…';
    try {
      const result = await post(endpoint, JSON.stringify({games}));
      if (signal.aborted) return;
      const updated = result.games.filter(game => game.existing).length;
      const added = result.games.length - updated;
      if (disclosure.open && (disclosure.contains(document.activeElement) || document.activeElement === document.body)) {
        trigger.focus({preventScroll: true});
      }
      disclosure.open = false;
      resetReview();
      toastStore.show({
        kind: 'success',
        message: `${added} ${added === 1 ? 'game' : 'games'} added · ${updated} ${updated === 1 ? 'game' : 'games'} updated`,
      });
    } catch (error) {
      if (!signal.aborted) {
        report((error as Error).message);
        save.textContent = `Import ${games.length} ${games.length === 1 ? 'game' : 'games'}`;
      }
    } finally {
      busy = false;
      save.disabled = reset.disabled = false;
      if (retiredStatus) retiredStatus.disabled = false;
      for (const input of inputs) input.disabled = false;
    }
  }, {signal});

  return () => {
    lifecycle.abort();
    reviewBindings?.abort();
  };
}
