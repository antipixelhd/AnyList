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
      { href: '/user-settings', label: 'Profile' },
      { href: '/settings', label: 'Account' },
      { href: '/settings/notifications', label: 'Notifications' },
    ],
  },
  {
    label: 'Library',
    links: [
      { href: '/settings/media', label: 'Media' },
      { href: '/settings/lists', label: 'Lists' },
      { href: '/connections?section=imports', label: connectionSections.imports },
    ],
  },
  {
    label: 'Integrations',
    links: [
      { href: '/connections', label: connectionSections.connections },
      { href: '/connections?section=apps', label: connectionSections.apps },
      { href: '/connections?section=developer', label: connectionSections.developer },
    ],
  },
];

export function isSettingsLinkActive(href: string, current: URL): boolean {
  const target = new URL(href, current);
  if (target.pathname !== current.pathname) return false;
  if (target.pathname !== '/connections') return true;
  return connectionSection(target) === connectionSection(current);
}
