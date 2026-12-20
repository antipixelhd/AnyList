const PROFILE_BACKGROUND_ASPECT = 1700 / 330;

export type ProfileImageKind = 'avatar' | 'background';
type ProfileCrop = {x:number;y:number;zoom:number};
type ProfileImageState = { avatar?: string | null; background?: string | null; backgroundCrop?: ProfileCrop; version: string };

declare global {
  interface Window { __anyListProfileImages?: ProfileImageState; __anyListProfileImageSyncMounted?: boolean }
}

export const profileImageSource = (url: string, version: string) => {
  if (/^(?:[a-z][a-z\d+.-]*:)?\/\//i.test(url)) return url;
  try {
    const base = typeof location !== 'undefined' ? location.origin : 'https://anylist.local';
    const parsed = new URL(url, base);
    parsed.searchParams.set('v', version);
    return parsed.pathname + parsed.search + parsed.hash;
  } catch {
    return url + (url.includes('?') ? '&' : '?') + 'v=' + encodeURIComponent(version);
  }
};

const state = () => window.__anyListProfileImages;

function renderAvatar(url: string | null, version: string) {
  for (const host of document.querySelectorAll<HTMLElement>('[data-appbar-avatar], [data-profile-avatar][data-profile-owner="yes"]')) {
    const fallback = host.dataset.profileAvatarFallback || '?';
    if (url) {
      const image = host.querySelector<HTMLImageElement>('img') || document.createElement('img');
      image.src = profileImageSource(url, version);
      image.alt = '';
      host.replaceChildren(image);
    } else {
      const span = document.createElement('span');
      span.setAttribute('aria-hidden', 'true');
      span.textContent = fallback;
      host.replaceChildren(span);
    }
  }
}

function renderBackground(url: string | null, version: string, crop?: ProfileCrop) {
  const framing = crop || {x:50,y:50,zoom:1};
  for (const hero of document.querySelectorAll<HTMLElement>('[data-profile-hero][data-profile-owner="yes"]')) {
    const frame = hero.querySelector<HTMLElement>('[data-profile-background-frame]');
    if (!url) { frame?.remove(); continue; }
    const nextFrame = frame || document.createElement('div');
    nextFrame.className = 'profile-background-frame';
    nextFrame.dataset.profileBackgroundFrame = '';
    nextFrame.style.setProperty('--profile-background-aspect', String(PROFILE_BACKGROUND_ASPECT));
    const image = nextFrame.querySelector<HTMLImageElement>('[data-profile-background]') || document.createElement('img');
    image.className = 'profile-background';
    image.dataset.profileBackground = '';
    image.dataset.profileOwner = 'yes';
    image.alt = '';
    image.referrerPolicy = 'no-referrer';
    image.style.objectPosition = `${framing.x}% ${framing.y}%`;
    image.style.transform = `scale(${framing.zoom})`;
    image.style.transformOrigin = `${framing.x}% ${framing.y}%`;
    image.src = profileImageSource(url, version);
    if (!image.parentElement) nextFrame.append(image);
    if (!frame) hero.prepend(nextFrame);
  }
}

function renderPreview(kind: ProfileImageKind, url: string | null, version: string) {
  for (const section of document.querySelectorAll<HTMLElement>(`[data-profile-image="${kind}"]`)) {
    const preview = section.querySelector<HTMLElement>('[data-profile-preview]');
    const image = section.querySelector<HTMLImageElement>('[data-profile-preview-image]');
    if (!preview || !image) continue;
    preview.hidden = !url;
    if (url) image.src = profileImageSource(url, version);
    else image.removeAttribute('src');
  }
}

export function syncProfileImages() {
  const current = state();
  if (!current) return;
  if (current.avatar !== undefined) renderAvatar(current.avatar, current.version);
  if (current.background !== undefined) renderBackground(current.background, current.version, current.backgroundCrop);
  if (current.avatar !== undefined) renderPreview('avatar', current.avatar, current.version);
  if (current.background !== undefined) renderPreview('background', current.background, current.version);
}

let profileImageChannel: BroadcastChannel | undefined;
function imageChannel() {
  if (profileImageChannel || typeof BroadcastChannel === 'undefined') return profileImageChannel;
  profileImageChannel = new BroadcastChannel('anylist-profile-images');
  return profileImageChannel;
}

export function publishProfileImageChange(kind: ProfileImageKind, url: string | null, backgroundCrop?: ProfileCrop) {
  const version = String(Date.now());
  const current = window.__anyListProfileImages || {version};
  window.__anyListProfileImages = {...current, [kind]: url, ...(kind === 'background' ? {backgroundCrop} : {}), version};
  syncProfileImages();
  const detail = {kind, url, backgroundCrop, version};
  imageChannel()?.postMessage(detail);
  document.dispatchEvent(new CustomEvent('anylist:profile-image-changed', {detail}));
}

export function mountProfileImageSync() {
  if (window.__anyListProfileImageSyncMounted) { syncProfileImages(); return () => {}; }
  window.__anyListProfileImageSyncMounted = true;
  const onPageLoad = () => syncProfileImages();
  const channel = imageChannel();
  const onMessage = (event: MessageEvent<{kind: ProfileImageKind; url: string | null; backgroundCrop?: ProfileCrop; version: string}>) => {
    const detail = event.data;
    if (!detail?.kind || !detail.version) return;
    const current = window.__anyListProfileImages || {version: detail.version};
    window.__anyListProfileImages = {...current, [detail.kind]: detail.url, ...(detail.kind === 'background' ? {backgroundCrop: detail.backgroundCrop} : {}), version: detail.version};
    syncProfileImages();
    document.dispatchEvent(new CustomEvent('anylist:profile-image-changed', {detail}));
  };
  document.addEventListener('astro:page-load', onPageLoad);
  channel?.addEventListener('message', onMessage);
  onPageLoad();
  return () => { document.removeEventListener('astro:page-load', onPageLoad); channel?.removeEventListener('message', onMessage); };
}
