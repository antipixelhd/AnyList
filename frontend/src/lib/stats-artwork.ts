import { responsiveArtwork } from './responsive-artwork.ts';

export function statisticsArtwork(source: string | null, kind: 'poster' | 'person-poster' | 'portrait' = 'poster') {
  const sizes = {
    poster: '(max-width:650px) 20vw, 90px',
    'person-poster': '(max-width:650px) 15vw, 70px',
    portrait: '(max-width:650px) 72px, 110px',
  };
  return responsiveArtwork(source, { size: 'w185', sizes: sizes[kind], route: 'direct' });
}

/** Adopt SSR artwork and swap decoded replacements without hiding the current image. */
export function createStatisticsArtwork(signal: AbortSignal) {
  const requests = new WeakMap<HTMLElement, { signature: string; abort: AbortController }>();
  const seen = new Set<string>();

  const set = (slot: HTMLElement, urls: string | string[] | null, label: string,
    kind: Parameters<typeof statisticsArtwork>[1] = 'poster') => {
    const sources = (Array.isArray(urls) ? urls : [urls])
      .map(url => statisticsArtwork(url, kind)).filter(source => source !== null);
    const signature = JSON.stringify(sources);
    const previous = requests.get(slot);
    if (previous?.signature === signature) return;
    previous?.abort.abort();
    const abort = new AbortController();
    requests.set(slot, { signature, abort });
    const lifetime = AbortSignal.any([signal, abort.signal]);
    if (lifetime.aborted) return;
    let current = slot.querySelector<HTMLImageElement>('img:not([data-stats-artwork-pending])');
    let placeholder = slot.querySelector<HTMLElement>('[data-stats-artwork-placeholder]');
    const started = performance.now();

    function showPlaceholder() {
      current?.remove();
      if (!placeholder) {
        placeholder = slot.ownerDocument.createElement('span');
        placeholder.dataset.statsArtworkPlaceholder = '';
        placeholder.className = kind === 'portrait' ? 'stats-actor-placeholder' : 'stats-genre-placeholder';
        placeholder.setAttribute('aria-hidden', 'true');
        slot.prepend(placeholder);
      }
      placeholder.textContent = label.slice(0, 1);
    }

    function load(index: number) {
      if (lifetime.aborted) return;
      const source = sources[index];
      if (!source) {
        showPlaceholder();
        return;
      }
      if (current?.getAttribute('src') === source.src &&
          (current.getAttribute('srcset') || '') === (source.srcset || '') &&
          (current.getAttribute('sizes') || '') === (source.sizes || '') &&
          (!current.complete || current.naturalWidth)) {
        const adopted = current;
        if (adopted.complete) seen.add(source.src);
        else adopted.addEventListener('load', () => seen.add(source.src), { once: true, signal: lifetime });
        adopted.addEventListener('error', () => load(index + 1), { once: true, signal: lifetime });
        return;
      }
      const candidate = slot.ownerDocument.createElement('img');
      candidate.alt = '';
      candidate.draggable = false;
      candidate.loading = 'lazy';
      candidate.dataset.artworkFallback = 'true';
      candidate.dataset.statsArtworkPending = '';
      const removePending = () => candidate.remove();
      const failed = () => {
        lifetime.removeEventListener('abort', removePending);
        candidate.remove();
        load(index + 1);
      };
      lifetime.addEventListener('abort', removePending, { once: true });
      candidate.addEventListener('error', failed, { once: true, signal: lifetime });
      candidate.addEventListener('load', async () => {
        try {
          await candidate.decode();
        } catch {
          if (lifetime.aborted) return;
          failed();
          return;
        }
        if (lifetime.aborted) return;
        lifetime.removeEventListener('abort', removePending);
        candidate.removeEventListener('error', failed);
        if (!slot.isConnected) { candidate.remove(); return; }
        const reveal = !current?.naturalWidth && !seen.has(source.src) && performance.now() - started > 120 &&
          !candidate.ownerDocument.defaultView?.matchMedia('(prefers-reduced-motion: reduce)').matches;
        seen.add(source.src);
        current?.remove();
        current = candidate;
        placeholder?.remove();
        placeholder = null;
        delete candidate.dataset.statsArtworkPending;
        if (reveal) {
          const animation = candidate.animate({ opacity: [0, 1] }, { duration: 180, easing: 'ease-out' });
          const view = candidate.ownerDocument.defaultView;
          const reduced = view?.matchMedia('(prefers-reduced-motion: reduce)');
          const stop = () => animation.cancel();
          lifetime.addEventListener('abort', stop, { once: true });
          reduced?.addEventListener('change', stop, { once: true });
          const cleanup = () => {
            lifetime.removeEventListener('abort', stop);
            reduced?.removeEventListener('change', stop);
          };
          void animation.finished.then(cleanup, cleanup);
        }
      }, { once: true, signal: lifetime });
      if (!current?.getAttribute('src')) showPlaceholder();
      if (source.sizes) candidate.sizes = source.sizes;
      if (source.srcset) candidate.srcset = source.srcset;
      candidate.src = source.src;
      slot.prepend(candidate);
    }
    load(0);
  };
  return Object.assign(set, {
    release(container: HTMLElement) {
      for (const slot of [container, ...container.querySelectorAll<HTMLElement>('.stats-genre-poster, .stats-actor-portrait')]) {
        requests.get(slot)?.abort.abort();
        requests.delete(slot);
      }
    },
  });
}
