import test from 'node:test';
import assert from 'node:assert/strict';
import {mountProfileImageSync, profileImageSource, publishProfileImageChange} from '../src/lib/profile-image-sync.ts';

test('profile image sources replace cache versions for same-origin routes and preserve external URLs', () => {
  assert.equal(profileImageSource('/api/proxy/profile/avatar/7', '123'), '/api/proxy/profile/avatar/7?v=123');
  assert.equal(profileImageSource('/api/proxy/profile/avatar/7?v=old', '123'), '/api/proxy/profile/avatar/7?v=123');
  assert.equal(profileImageSource('/api/proxy/profile/background/7?size=original', '456'), '/api/proxy/profile/background/7?size=original&v=456');
  assert.equal(profileImageSource('https://cdn.example/banner.jpg?token=abc', '789'), 'https://cdn.example/banner.jpg?token=abc');
});

test('profile image sync updates topbar, owner profile hero, and broadcasts across tabs', () => {
  const makeEl = (tag) => {
    const el = {
      tagName: tag.toUpperCase(),
      className: '',
      dataset: {},
      attrs: {},
      style: {
        props: {},
        setProperty(k, v) { this.props[k] = v; },
      },
      children: [],
      parentElement: null,
      textContent: '',
      alt: '',
      src: '',
      referrerPolicy: '',
      setAttribute(k, v) { this.attrs[k] = v; },
      removeAttribute(k) { delete this.attrs[k]; if (k === 'src') this.src = ''; },
      replaceChildren(...nodes) {
        for (const c of this.children) c.parentElement = null;
        this.children = nodes;
        for (const c of nodes) c.parentElement = el;
      },
      append(...nodes) {
        for (const c of nodes) { c.parentElement = el; this.children.push(c); }
      },
      prepend(...nodes) {
        for (const c of nodes) c.parentElement = el;
        this.children.unshift(...nodes);
      },
      remove() {
        if (!this.parentElement) return;
        this.parentElement.children = this.parentElement.children.filter(c => c !== this);
        this.parentElement = null;
      },
      querySelector(sel) {
        if (sel === 'img') return this.children.find(c => c.tagName === 'IMG') || null;
        if (sel === '[data-profile-background-frame]') return this.children.find(c => 'profileBackgroundFrame' in c.dataset) || null;
        if (sel === '[data-profile-background]') return this.children.find(c => 'profileBackground' in c.dataset) || null;
        return null;
      },
    };
    return el;
  };

  const appbarAvatar = makeEl('a');
  appbarAvatar.dataset.profileAvatarFallback = 'J';
  const profileAvatar = makeEl('div');
  profileAvatar.dataset.profileAvatarFallback = 'J';
  const hero = makeEl('section');
  const listeners = new Map();
  const dispatched = [];
  const posted = [];

  class FakeBroadcastChannel {
    constructor(name) { this.name = name; this.listeners = []; }
    postMessage(msg) { posted.push(msg); }
    addEventListener(type, fn) { if (type === 'message') this.listeners.push(fn); }
    removeEventListener(type, fn) { this.listeners = this.listeners.filter(l => l !== fn); }
  }

  const prev = {
    window: globalThis.window,
    document: globalThis.document,
    location: globalThis.location,
    BroadcastChannel: globalThis.BroadcastChannel,
    CustomEvent: globalThis.CustomEvent,
  };

  try {
    globalThis.window = {};
    globalThis.location = {origin: 'https://anylist.example'};
    globalThis.BroadcastChannel = FakeBroadcastChannel;
    globalThis.CustomEvent = class { constructor(type, init) { this.type = type; this.detail = init?.detail; } };
    globalThis.document = {
      createElement: makeEl,
      querySelectorAll(sel) {
        if (sel.includes('data-appbar-avatar')) return [appbarAvatar, profileAvatar];
        if (sel.includes('data-profile-hero')) return [hero];
        return [];
      },
      addEventListener(type, fn) { listeners.set(type, fn); },
      removeEventListener(type) { listeners.delete(type); },
      dispatchEvent(ev) { dispatched.push(ev); },
    };

    const unmount = mountProfileImageSync();
    publishProfileImageChange('avatar', '/api/proxy/profile/avatar/7');
    assert.equal(appbarAvatar.children[0].tagName, 'IMG');
    assert.match(appbarAvatar.children[0].src, /^\/api\/proxy\/profile\/avatar\/7\?v=\d+$/);
    assert.equal(profileAvatar.children[0].src, appbarAvatar.children[0].src);
    assert.equal(posted.length, 1);
    assert.equal(posted[0].kind, 'avatar');

    // Background created when previously absent, with crop framing applied
    publishProfileImageChange('background', 'https://cdn.example/hero.jpg', {x: 20, y: 80, zoom: 1.4});
    assert.equal(hero.children.length, 1);
    const frame = hero.children[0];
    assert.equal(frame.className, 'profile-background-frame');
    const bg = frame.children[0];
    assert.equal(bg.src, 'https://cdn.example/hero.jpg');
    assert.equal(bg.style.objectPosition, '20% 80%');
    assert.equal(bg.style.transform, 'scale(1.4)');

    // Removal restores avatar fallback and removes background frame
    publishProfileImageChange('avatar', null);
    assert.equal(appbarAvatar.children[0].tagName, 'SPAN');
    assert.equal(appbarAvatar.children[0].textContent, 'J');
    publishProfileImageChange('background', null);
    assert.equal(hero.children.length, 0);

    unmount();
  } finally {
    Object.assign(globalThis, prev);
  }
});
