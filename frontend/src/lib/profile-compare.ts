type CompareRow = {
  id: number; list_id?: number; title: string; type?: string; score: number | null;
  compare_score: number | null; poster?: string | null; image_url?: string | null;
  status?: string | null; year?: string | null; total_seconds?: number | null;
};
import { responsiveArtwork } from './responsive-artwork';

const escapeHtml = (value: unknown) => String(value ?? '').replace(/[&<>"']/g, char => ({
  '&':'&amp;', '<':'&lt;', '>':'&gt;', '"':'&quot;', "'":'&#39;',
}[char]!));
const scoreLabel = (value: number | null) => value == null ? '—' : Number(value).toFixed(1).replace(/\.0$/, '');

function mountCompare() {
  document.querySelectorAll<HTMLElement>('[data-profile-compare]').forEach(button => {
    if (button.dataset.compareMounted) return;
    button.dataset.compareMounted = 'yes';
    const root = button.closest<HTMLElement>('[data-virtual-list]');
    const groups = root?.querySelector<HTMLElement>('#entry-groups');
    if (!root || !groups) return;
    let compareShell: HTMLElement | null = null;
    let savedMarkup = groups.innerHTML;
    let showAll = false;
    let sort: 'target' | 'viewer' = 'target';
    let loading = false;

    const render = (rows: CompareRow[]) => {
      const targetColor = document.body.dataset.themeOwnerColor || '#3db4f2';
      const viewerColor = document.body.dataset.themeViewerColor || '#3db4f2';
      const viewerDisplayColor = viewerColor.toLowerCase() === targetColor.toLowerCase()
        ? `color-mix(in srgb, ${viewerColor} 68%, white)` : viewerColor;
      const domain = button.dataset.compareDomain;
      const targetLabel = button.dataset.compareUsername || 'Their';
      const rowHtml = (row: CompareRow) => {
        const id = row.id ?? row.list_id;
        const artwork = responsiveArtwork(row.poster || row.image_url, {size:'w185', sizes:'44px', route:'direct'});
        const href = domain === 'game' ? `/games/${id}` : `/title/${id}`;
        return `<article class="compare-row" data-compare-row>
          <div class="compare-cover">${artwork?.src ? `<img src="${escapeHtml(artwork.src)}"${artwork.srcset ? ` srcset="${escapeHtml(artwork.srcset)}" sizes="44px"` : ''} alt="" loading="lazy">` : ''}</div>
          <div class="compare-title"><a href="${href}">${escapeHtml(row.title)}</a>${row.year ? `<small>${escapeHtml(row.year)}</small>` : ''}</div>
          <span class="compare-score compare-score-target" style="color:${escapeHtml(targetColor)}">${scoreLabel(row.score)}</span>
          <span class="compare-score compare-score-viewer" style="color:${escapeHtml(viewerDisplayColor)}">${scoreLabel(row.compare_score)}</span>
        </article>`;
      };
      compareShell!.innerHTML = `<div class="compare-toolbar">
        <strong>Compared scores</strong><span>${rows.length} ${rows.length === 1 ? 'title' : 'titles'}</span>
        <button type="button" data-compare-all>${showAll ? 'Show rated together' : 'Show all'}</button>
        <button type="button" data-compare-close>Close</button>
      </div><div class="compare-table" style="--compare-target:${escapeHtml(targetColor)};--compare-viewer:${escapeHtml(viewerDisplayColor)}">
        <div class="compare-head"><span></span><span>Title</span><button type="button" data-compare-sort="target">${escapeHtml(targetLabel)}</button><button type="button" data-compare-sort="viewer">You</button></div>${rows.length ? `<div class="compare-viewport" style="height:${rows.length * 54 + 8}px"><div class="compare-window"></div></div>` : '<p class="compare-empty">No titles have scores from both profiles.</p>'}
      </div>`;
      if (rows.length) {
        const viewport = compareShell!.querySelector<HTMLElement>('.compare-viewport')!;
        const window = compareShell!.querySelector<HTMLElement>('.compare-window')!;
        const paintWindow = () => {
          const start = Math.max(0, Math.floor(viewport.scrollTop / 54) - 8);
          const end = Math.min(rows.length, start + 32);
          window.style.transform = `translateY(${start * 54}px)`;
          window.innerHTML = rows.slice(start, end).map(rowHtml).join('');
        };
        viewport.addEventListener('scroll', paintWindow, { passive: true });
        paintWindow();
      }
      compareShell!.querySelector<HTMLButtonElement>('[data-compare-all]')!.addEventListener('click', () => {
        showAll = !showAll; void load();
      });
      compareShell!.querySelector<HTMLButtonElement>('[data-compare-close]')!.addEventListener('click', close);
      compareShell!.querySelectorAll<HTMLButtonElement>('[data-compare-sort]').forEach(control => control.addEventListener('click', () => {
        sort = control.dataset.compareSort as 'target' | 'viewer'; void load();
      }));
    };
    const load = async () => {
      if (loading) return;
      loading = true;
      compareShell!.setAttribute('aria-busy', 'true');
      try {
        const username = encodeURIComponent(button.dataset.compareUsername!);
        const scope = button.dataset.compareScope || 'all';
        const endpoint = button.dataset.compareDomain === 'game'
          ? `/api/proxy/tracking/games/users/${username}/compare`
          : `/api/proxy/tracking/profile/${username}/${scope}/compare`;
        const current = new URLSearchParams(location.search);
        const params = new URLSearchParams({show_all: String(showAll), sort});
        for (const key of ['status', 'q', 'genre', 'year', 'favorites']) {
          const value = current.get(key);
          if (value !== null) params.set(key, value);
        }
        const response = await fetch(`${endpoint}?${params}`, {cache:'no-store'});
        if (!response.ok) throw new Error('Comparison unavailable');
        const payload = await response.json() as {results: CompareRow[]};
        render(payload.results || []);
      } catch {
        compareShell!.innerHTML = '<p class="compare-empty" role="alert">Comparison is temporarily unavailable.</p>';
      } finally { loading = false; compareShell!.removeAttribute('aria-busy'); }
    };
    function open() {
      if (compareShell) return;
      savedMarkup = groups!.innerHTML;
      groups!.hidden = true;
      compareShell = document.createElement('section');
      compareShell.className = 'profile-compare-shell';
      compareShell.setAttribute('aria-label', 'Profile comparison');
      groups!.after(compareShell);
      button.textContent = 'Compare';
      button.setAttribute('aria-pressed', 'true');
      void load();
    }
    function close() {
      if (!compareShell) return;
      compareShell.remove(); compareShell = null; groups!.hidden = false; groups!.innerHTML = savedMarkup;
      button.textContent = 'Compare'; button.setAttribute('aria-pressed', 'false');
    }
    button.addEventListener('click', () => compareShell ? close() : open());
  });
}

document.addEventListener('astro:page-load', mountCompare);
if (document.readyState !== 'loading') mountCompare();
