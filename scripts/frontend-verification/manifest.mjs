/**
 * Route families used by the universal frontend verification runner.
 * Paths are deliberately supplied by the environment so this manifest never
 * contains account names, tokens, or assumptions about a user's data.
 */
export const FRONTEND_VERIFICATION_FAMILIES = Object.freeze({
  browse: {
    routeEnv: 'ANYLIST_VERIFY_BROWSE_PATH',
    defaultPath: '/browse',
    readySelectors: ['[data-browse-root]', 'main'],
  },
  detail: {
    routeEnv: 'ANYLIST_VERIFY_DETAIL_PATH',
    defaultPath: null,
    readySelectors: ['.media-detail', '[data-detail-root]', 'main'],
  },
  profile: {
    routeEnv: 'ANYLIST_VERIFY_PROFILE_PATH',
    defaultPath: null,
    readySelectors: ['[data-profile-panels]', 'main'],
  },
  settings: {
    routeEnv: 'ANYLIST_VERIFY_SETTINGS_PATH',
    defaultPath: '/settings',
    readySelectors: ['main'],
  },
});

export function resolveFamilyRoutes(familyName, env = process.env) {
  const family = FRONTEND_VERIFICATION_FAMILIES[familyName];
  if (!family) throw new Error(`Unknown frontend verification family: ${familyName}`);
  const configured = env[family.routeEnv]?.trim();
  return configured || family.defaultPath ? [configured || family.defaultPath] : [];
}
