export const connectionSections = {
  connections: 'Media connections',
  apps: 'Device access',
  imports: 'Import data',
  developer: 'Developer',
} as const;

export function connectionSection(url: URL): keyof typeof connectionSections {
  const section = url.searchParams.get('section');
  return section && Object.hasOwn(connectionSections, section)
    ? section as keyof typeof connectionSections
    : 'connections';
}

export const settingsGroups = [
  {
    label: 'Personal',
    links: [
      { href: '/user-settings', label: 'Profile', icon: 'user' },
      { href: '/settings', label: 'Account', icon: 'lock' },
      { href: '/settings/notifications', label: 'Notifications', icon: 'bell' },
    ],
  },
  {
    label: 'Library',
    links: [
      { href: '/settings/media', label: 'Media', icon: 'film' },
      { href: '/settings/lists', label: 'Lists', icon: 'list' },
      { href: '/connections?section=imports', label: connectionSections.imports, icon: 'inbox' },
    ],
  },
  {
    label: 'Integrations',
    links: [
      { href: '/connections', label: connectionSections.connections, icon: 'plug' },
      { href: '/connections?section=apps', label: connectionSections.apps, icon: 'display' },
      { href: '/connections?section=developer', label: connectionSections.developer, icon: 'sliders' },
    ],
  },
];

export function isSettingsLinkActive(href: string, current: URL): boolean {
  const target = new URL(href, current);
  if (target.pathname !== current.pathname) return false;
  if (target.pathname !== '/connections') return true;
  return connectionSection(target) === connectionSection(current);
}
