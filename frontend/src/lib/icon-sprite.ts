import {
  faArrowRight,
  faArrowsRotate,
  faShuffle,
  faBell,
  faBuilding,
  faCalendarDays,
  faDesktop,
  faDivide,
  faHourglassHalf,
  faPercent,
  faCheck,
  faChevronDown,
  faChevronLeft,
  faChevronRight,
  faMagnifyingGlassPlus,
  faCircleExclamation,
  faCircleCheck,
  faCircleInfo,
  faCompass,
  faClock,
  faComment,
  faEllipsis,
  faEye,
  faEyeSlash,
  faArrowUpRightFromSquare,
  faFilm,
  faFloppyDisk,
  faGamepad,
  faGear,
  faGlobe,
  faHeart,
  faHouse,
  faInbox,
  faLink,
  faList,
  faLock,
  faMagnifyingGlass,
  faPen,
  faPlug,
  faPlay,
  faPlus,
  faRotateLeft,
  faRotateRight,
  faRightFromBracket,
  faScaleBalanced,
  faSliders,
  faSort,
  faTableCellsLarge,
  faStar,
  faTrash,
  faTv,
  faTriangleExclamation,
  faUser,
  faUsers,
  faXmark,
  type IconDefinition,
} from '@fortawesome/free-solid-svg-icons';

export const ICONS: Record<string, IconDefinition> = {
  'arrow-right': faArrowRight,
  'arrows-rotate': faArrowsRotate,
  shuffle: faShuffle,
  bell: faBell,
  building: faBuilding,
  calendar: faCalendarDays,
  display: faDesktop,
  divide: faDivide,
  hourglass: faHourglassHalf,
  percent: faPercent,
  check: faCheck,
  'circle-check': faCircleCheck,
  'chevron-down': faChevronDown,
  'chevron-left': faChevronLeft,
  'chevron-right': faChevronRight,
  'zoom-in': faMagnifyingGlassPlus,
  error: faCircleExclamation,
  'circle-exclamation': faCircleExclamation,
  info: faCircleInfo,
  clock: faClock,
  comment: faComment,
  browse: faCompass,
  ellipsis: faEllipsis,
  eye: faEye,
  'eye-slash': faEyeSlash,
  external: faArrowUpRightFromSquare,
  film: faFilm,
  save: faFloppyDisk,
  gamepad: faGamepad,
  gear: faGear,
  globe: faGlobe,
  heart: faHeart,
  home: faHouse,
  inbox: faInbox,
  link: faLink,
  list: faList,
  lock: faLock,
  search: faMagnifyingGlass,
  edit: faPen,
  plug: faPlug,
  play: faPlay,
  plus: faPlus,
  undo: faRotateLeft,
  'progress-next': faRotateRight,
  'sign-out': faRightFromBracket,
  compare: faScaleBalanced,
  sliders: faSliders,
  sort: faSort,
  grid: faTableCellsLarge,
  star: faStar,
  trash: faTrash,
  tv: faTv,
  warning: faTriangleExclamation,
  user: faUser,
  users: faUsers,
  close: faXmark,
};

export function iconSymbolId(name: string): string {
  return `al-ico-${name}`;
}

function escapeAttr(value: string): string {
  return value
    .replaceAll('&', '&amp;')
    .replaceAll('"', '&quot;')
    .replaceAll('<', '&lt;')
    .replaceAll('>', '&gt;');
}

function pathElements(svgPathData: string | string[]): string {
  if (Array.isArray(svgPathData)) {
    return svgPathData.map((d) => `<path fill="currentColor" d="${d}"/>`).join('');
  }
  return `<path fill="currentColor" d="${svgPathData}"/>`;
}

let cachedSpriteDefs: string | null = null;

/** Build the single shared <defs> symbol block once per server process. */
export function buildIconSpriteDefs(): string {
  if (cachedSpriteDefs !== null) return cachedSpriteDefs;
  const symbols: string[] = [];
  for (const [name, def] of Object.entries(ICONS)) {
    const [width, height, , , svgPathData] = def.icon;
    symbols.push(
      `<symbol id="${iconSymbolId(name)}" viewBox="0 0 ${width} ${height}">${pathElements(svgPathData)}</symbol>`,
    );
  }
  cachedSpriteDefs = symbols.join('');
  return cachedSpriteDefs;
}

const useHtmlCache = new Map<string, string>();

/** Render a compact <svg><use href="#al-ico-..."/></svg> matching Font Awesome classes & semantics. */
export function renderSpriteIconHtml(
  name: string,
  label: string | undefined,
  className: string,
  fixedWidth: boolean,
  rotate: number | undefined,
): string {
  const key = `${name}|${label ?? ''}|${className}|${fixedWidth ? 1 : 0}|${rotate ?? ''}`;
  const cached = useHtmlCache.get(key);
  if (cached !== undefined) return cached;
  const def = ICONS[name];
  if (!def) throw new Error(`Unknown Font Awesome icon: ${name}`);
  const [width, height] = def.icon;
  const classes = [
    'svg-inline--fa',
    `fa-${def.iconName}`,
    'ui-icon-svg',
    ...(fixedWidth ? ['ui-icon-fixed'] : []),
    ...className.split(' ').filter(Boolean),
  ].join(' ');
  const a11y = label
    ? `role="img" aria-label="${escapeAttr(label)}"`
    : 'aria-hidden="true" focusable="false"';
  const styleAttr = rotate ? ` style="transform:rotate(${rotate}deg)"` : '';
  const html = `<svg ${a11y} data-prefix="${def.prefix}" data-icon="${def.iconName}" class="${escapeAttr(classes)}" xmlns="http://www.w3.org/2000/svg" viewBox="0 0 ${width} ${height}"${styleAttr}><use href="#${iconSymbolId(name)}"/></svg>`;
  if (useHtmlCache.size < 2048) useHtmlCache.set(key, html);
  return html;
}
