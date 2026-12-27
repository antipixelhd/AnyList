# ruff: noqa: F401,F403,F405,F722,F811
from ._shared import *

def _compact_igdb(raw: dict) -> dict:
    game = {field: raw[field] for field in COMPACT_FIELDS if field in raw}
    # Launch filenames are not aliases. One Game.exe label alone collides with
    # thousands of unrelated games. Never filter the actual primary title.
    labels = [row for key in ('alternative_names', 'game_localizations')
              for row in raw.get(key) or [] if isinstance(row, dict)
              and isinstance(row.get('name'), str) and row['name'].strip()
              and not row['name'].strip().casefold().endswith('.exe')]
    if labels or 'alternative_names' in game:
        game['alternative_names'] = labels
    return game

def _reference_aliases(title, aliases, akas):
    # These are labels of the same release, not working titles, subtitles,
    # episodes, bootlegs, reissues or abbreviations. Keep the provider data intact.
    labels = list(aliases) if isinstance(aliases, list) else []
    for row in akas or []:
        if not isinstance(row, dict) or row.get('types') != r'\N':
            continue
        attr, label = row.get('attributes'), row.get('title')
        # Literal translations and unspecified regional labels are useful for
        # romanized titles. Exclude short names and generic single words.
        if (attr in {'complete title', 'long title', 'game box title', 'alternative spelling',
                     'alternative transliteration', 'transliterated title'}
                or (attr in {r'\N', 'literal title', 'literal English title'}
                    and len(spelling(label)) >= 10 and ' ' in spelling(label))):
            labels.append(label)
    return list(dict.fromkeys(name for name in labels if isinstance(name, str) and name.strip() and name != title))

def _igdb_names(raw: dict) -> list[str]:
    names = []
    if isinstance(raw.get('name'), str) and raw['name'].strip():
        names.append(raw['name'])
    for alt in raw.get('alternative_names') or []:
        if isinstance(alt, dict) and isinstance(alt.get('name'), str) and alt['name'].strip():
            names.append(alt['name'])
    return names

def _is_sport(raw: dict) -> bool:
    return any(isinstance(g, dict) and g.get('name') == 'Sport' for g in raw.get('genres') or [])

def _spacing_key(name):
    words = spelling(name).split()
    if len(words) >= 3 and sum(len(word) for word in words if word.isalpha()) >= 14:
        return ''.join(words)
    return None

def _single_compound(one, two):
    """Allow one split/join in a long title with at least two unchanged words."""
    left, right = spelling(one).split(), spelling(two).split()
    if len(left) > len(right):
        left, right = right, left
    if len(left) < 3 or len(right) <= len(left):
        return False
    width = len(right) - len(left) + 1
    return any(word.isalpha() and left[:i] == right[:i] and left[i+1:] == right[i+width:]
               and word == ''.join(right[i:i+width]) for i, word in enumerate(left))

class LocalIGDBMirror:
    """In-memory indexed view of a complete local IGDB capture SQLite database."""

    def __init__(self, sqlite_path: str | Path):
        self.path = Path(sqlite_path)
        self.games: dict[int, dict] = {}
        self.by_spelling: dict[str, set[int]] = {}
        self.by_format: dict[str, set[int]] = {}
        self.by_spacing: dict[str, list[int]] = {}
        self.by_parent_spelling: dict[str, set[int]] = {}
        self.by_parent_format: dict[str, set[int]] = {}
        self.sports_by_base_format: dict[str, set[int]] = {}

    def load(self) -> int:
        uri = self.path.resolve().as_uri() + '?mode=ro'
        conn = sqlite3.connect(uri, uri=True, timeout=5)
        try:
            for gid, facts_str in conn.execute('SELECT id, facts FROM games'):
                raw = _compact_igdb(json.loads(facts_str))
                self.games[gid] = raw
                if key := _spacing_key(raw.get('name')):
                    self.by_spacing.setdefault(key, []).append(gid)
                for name in _igdb_names(raw):
                    sp = spelling(name)
                    if sp:
                        self.by_spelling.setdefault(sp, set()).add(gid)
                    for fmt in title_formats(name):
                        self.by_format.setdefault(fmt, set()).add(gid)
                kind = igdb_game_class(raw)
                if kind in CREDIT_CHILDREN:
                    parent = raw.get('parent_game')
                    if isinstance(parent, dict) and isinstance(parent.get('name'), str):
                        psp = spelling(parent['name'])
                        if psp:
                            self.by_parent_spelling.setdefault(psp, set()).add(gid)
                        if kind == 'episode':
                            for fmt in title_formats(parent['name']):
                                self.by_parent_format.setdefault(fmt, set()).add(gid)
                if kind == 'game' and not raw.get('parent_game') and not raw.get('version_parent') and _is_sport(raw):
                    m = ANNUAL_RE.fullmatch(raw.get('name', ''))
                    if m:
                        for fmt in title_formats(m[1]):
                            self.sports_by_base_format.setdefault(fmt, set()).add(gid)
        finally:
            conn.close()
        return len(self.games)

    def candidates_for_title(self, imdb_title: dict) -> list[dict]:
        names = [imdb_title.get('title', ''), *(imdb_title.get('aliases') or [])]
        ids: set[int] = set()
        for name in names:
            if not isinstance(name, str) or not name.strip():
                continue
            sp = spelling(name)
            if sp and sp in self.by_spelling:
                ids.update(self.by_spelling[sp])
            for fmt in title_formats(name):
                if fmt in self.by_format:
                    ids.update(self.by_format[fmt])
                if fmt in self.sports_by_base_format:
                    ids.update(self.sports_by_base_format[fmt])
        primary = imdb_title.get('title', '')
        if isinstance(primary, str):
            if ':' in primary:
                psp = spelling(primary.split(':', 1)[0])
                if psp in self.by_parent_spelling:
                    ids.update(self.by_parent_spelling[psp])
            ep = EPISODE_RE.fullmatch(primary)
            if ep:
                for fmt in title_formats(ep[1]):
                    if fmt in self.by_parent_format:
                        ids.update(self.by_parent_format[fmt])
        return [self.games[gid] for gid in sorted(ids)]

class LocalReferenceIndex:
    """In-memory index of active PostgreSQL IMDb and Wikidata reference generations."""

    def __init__(self):
        self.imdb_generation: str | None = None
        self.imdb_observed_at: str | None = None
        self.imdb_by_id: dict[str, dict] = {}
        self.imdb_by_spelling: dict[str, list[str]] = {}
        self.imdb_by_format: dict[str, list[str]] = {}
        self.imdb_by_colon_prefix: dict[str, list[str]] = {}
        self.imdb_by_ep_prefix_format: dict[str, list[str]] = {}

        self.wiki_generation: str | None = None
        self.wiki_observed_at: str | None = None
        self.wiki_is_complete: bool = False
        self.wiki_by_igdb_id: dict[int, list[dict]] = {}
        self.wiki_by_slug: dict[str, list[dict]] = {}
        self.wiki_by_imdb_id: dict[str, list[dict]] = {}

    async def load(self, sessions) -> dict:
        stamp = now()
        async with sessions() as db:
            imdb_gen = (
                await db.execute(
                    select(GameMappingGeneration.id, GameMappingGeneration.observed_at).where(
                        GameMappingGeneration.source == 'imdb',
                        GameMappingGeneration.active.is_(True),
                        GameMappingGeneration.observed_at >= stamp - timedelta(days=2),
                    )
                )
            ).one_or_none()
            if not imdb_gen:
                raise RuntimeError('No fresh active IMDb mapping generation found (observed within 2 days)')
            self.imdb_generation = imdb_gen.id
            self.imdb_observed_at = imdb_gen.observed_at.isoformat()

            stream = await db.stream(
                select(
                    GameMappingReference.native,
                    GameMappingReference.title,
                    GameMappingReference.year,
                    GameMappingReference.names,
                    GameMappingReference.data['value']['aliases'].label('aliases'),
                    GameMappingReference.data['value']['akas'].label('akas'),
                ).where(
                    GameMappingReference.generation == imdb_gen.id,
                    GameMappingReference.native.startswith('tt'),
                )
            )
            async for batch in stream.partitions(5000):
                for native, title, year, names, aliases, akas in batch:
                    alias_list = _reference_aliases(title, aliases, akas)
                    val = {'id': native, 'title': title, 'year': year, 'aliases': alias_list}
                    self.imdb_by_id[native] = val
                    for sp in set(names or []) | {spelling(name) for name in alias_list}:
                        self.imdb_by_spelling.setdefault(sp, []).append(native)
                    seen_fmt = set()
                    for label in (title, *alias_list):
                        if not isinstance(label, str) or not label.strip():
                            continue
                        for fmt in title_formats(label):
                            if fmt not in seen_fmt:
                                seen_fmt.add(fmt)
                                self.imdb_by_format.setdefault(fmt, []).append(native)
                    if isinstance(title, str):
                        if ':' in title:
                            psp = spelling(title.split(':', 1)[0])
                            if psp:
                                self.imdb_by_colon_prefix.setdefault(psp, []).append(native)
                        ep = EPISODE_RE.fullmatch(title)
                        if ep:
                            for fmt in title_formats(ep[1]):
                                self.imdb_by_ep_prefix_format.setdefault(fmt, []).append(native)

            wiki_gen = (
                await db.execute(
                    select(
                        GameMappingGeneration.id,
                        GameMappingGeneration.observed_at,
                        GameMappingGeneration.coverage,
                    ).where(
                        GameMappingGeneration.source == 'wikidata',
                        GameMappingGeneration.active.is_(True),
                    )
                )
            ).one_or_none()
            if wiki_gen:
                self.wiki_generation = wiki_gen.id
                self.wiki_observed_at = wiki_gen.observed_at.isoformat()
                scope = (wiki_gen.coverage or {}).get('scope')
                self.wiki_is_complete = bool(
                    scope in ('complete_wikidata_dump', 'complete_wikidata_game_links')
                    and wiki_gen.observed_at >= stamp - timedelta(days=7)
                )
                wstream = await db.stream(
                    select(
                        GameMappingReference.igdb_ids,
                        GameMappingReference.imdb_ids,
                        GameMappingReference.data['value'].label('value'),
                    ).where(GameMappingReference.generation == wiki_gen.id)
                )
                async for batch in wstream.partitions(2000):
                    for igdb_ids, imdb_ids, value in batch:
                        if not isinstance(value, dict):
                            continue
                        for gid in igdb_ids or []:
                            self.wiki_by_igdb_id.setdefault(int(gid), []).append(value)
                        for tid in imdb_ids or []:
                            if isinstance(tid, str) and tid:
                                self.wiki_by_imdb_id.setdefault(tid, []).append(value)
                        for row in best_claims(value, 'P5794'):
                            slug = snak_value(row.get('mainsnak'))
                            if isinstance(slug, str) and slug:
                                self.wiki_by_slug.setdefault(slug, []).append(value)

        return {
            'imdb_generation': self.imdb_generation,
            'imdb_titles': len(self.imdb_by_id),
            'wiki_generation': self.wiki_generation,
            'wiki_is_complete': self.wiki_is_complete,
            'wiki_igdb_ids': len(self.wiki_by_igdb_id),
            'wiki_slugs': len(self.wiki_by_slug),
        }

    def candidate_imdb_ids(self, raw: dict) -> list[str]:
        hits: set[str] = set()
        for name in _igdb_names(raw):
            sp = spelling(name)
            if sp and sp in self.imdb_by_spelling:
                hits.update(self.imdb_by_spelling[sp])
            for fmt in title_formats(name):
                if fmt in self.imdb_by_format:
                    hits.update(self.imdb_by_format[fmt])
        kind = igdb_game_class(raw)
        if kind in CREDIT_CHILDREN:
            parent = raw.get('parent_game')
            if isinstance(parent, dict) and isinstance(parent.get('name'), str):
                psp = spelling(parent['name'])
                if psp in self.imdb_by_colon_prefix:
                    hits.update(self.imdb_by_colon_prefix[psp])
                if kind == 'episode':
                    for fmt in title_formats(parent['name']):
                        if fmt in self.imdb_by_ep_prefix_format:
                            hits.update(self.imdb_by_ep_prefix_format[fmt])
        if kind == 'game' and not raw.get('parent_game') and not raw.get('version_parent') and _is_sport(raw):
            m = ANNUAL_RE.fullmatch(raw.get('name', ''))
            if m:
                for fmt in title_formats(m[1]):
                    if fmt in self.imdb_by_format:
                        hits.update(self.imdb_by_format[fmt])
        return sorted(hits)

    def wikidata_for_game(self, igdb_id: int, slug: str | None) -> list[dict]:
        seen = {}
        for item in self.wiki_by_igdb_id.get(igdb_id, ()):
            seen[item['id']] = item
        if slug:
            for item in self.wiki_by_slug.get(slug, ()):
                seen[item['id']] = item
        return list(seen.values())

