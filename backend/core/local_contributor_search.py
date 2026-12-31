"""Rank indexed public credits under the current viewer's discovery policy."""
import math
from datetime import date
from difflib import SequenceMatcher
from functools import lru_cache
from types import SimpleNamespace

from sqlalchemy import text
from core.discovery_policy import DEFAULT_MIN_POPULARITY
from core.result_categories import default_excluded_categories
from core.catalog_search import search_normalize
from core.game_search import matches_partial, normalized
from core.contributor_evidence import verification_policy
from core.studio_groups import matching_studio_members, studio_root, studio_members, studio_display_name


def prefix_bounds(term):
    value = term.lower()
    end = ord(value[-1]) + 1
    return value, value[:-1] + chr(0xe000 if end == 0xd800 else min(end, 0x10ffff))


@lru_cache(maxsize=128)
def name_query(kind, domain, size, mode, branded, preview, multiword=False):
    """Bound each indexed source before fetching roles, images and identities."""
    branches = []
    kinds = ('person', 'organization') if kind == 'all' else ('organization' if kind == 'studio' else 'person',)
    counts = []
    if domain != 'game':
        counts.append('work_count')
    if domain != 'movies_series':
        counts.append('game_work_count')
    for entity_kind in kinds:
        for count in counts:
            role = ('game_' if count == 'game_work_count' else '') + kind + '_count'
            where = f"kind='{entity_kind}' AND {count}>0"
            if entity_kind == 'person':
                # Probe the root's covering index before LIMIT so broad
                # prefixes can stop early on the ordered name index.
                where += ''' AND (SELECT 1 FROM catalogue_identities i
                    WHERE i.entity_id=catalogue_contributor_search.entity_id
                      AND i.namespace IN ('tmdb.person','imdb.person') LIMIT 1) IS NOT NULL'''
            if kind in ('actor', 'staff'):
                where += f' AND {role}>0'
            def branch(predicate, limit, order='', *, ordered_by_count=False):
                # Only branches whose matching index leads with {count} DESC may
                # sort directly on {count}; otherwise PostgreSQL 16 can pick a
                # full-table {count} DESC browse index instead of the name/trgm index.
                order_count = count if ordered_by_count else f'({count} + 0)'
                branches.append(f"""(SELECT entity_id FROM catalogue_contributor_search
                    WHERE {where} AND {predicate}
                    ORDER BY {order}{order_count} DESC,entity_id LIMIT {limit})""")
            if mode == 'contains':
                branch("search_text ILIKE :pattern ESCAPE '!'", 24)
            elif mode == 'similar':
                branch("search_text %>> :term", 16, 'strict_word_similarity(:term,search_text) DESC,')
            else:
                if mode == 'literal':
                    # Explicit pattern bounds use ix_contributor_short_name (text_pattern_ops)
                    # on PostgreSQL 16+ without falling back to a full {count} DESC scan.
                    branch('lower(name) ~>=~ :term AND lower(name) ~<=~ :term', 4)
                    if entity_kind == 'person' and size >= 4 and not multiword:
                        branch("lower(split_part(name,' ',-1))=:term", 5 if preview else 12, ordered_by_count=True)
                prefix = f'left(lower(name),{min(size,4)})=:bucket'
                if size > 4:
                    # Explicit pattern operators retain index bounds even after
                    # PostgreSQL switches to a generic prepared plan.
                    prefix = 'lower(name) ~>=~ :term AND lower(name) ~<~ :upper'
                branch(prefix, (7 if preview else 16) if mode == 'literal' else (14 if preview else 32),
                       ordered_by_count=size <= 4)
    if branded:
        branches.append("""SELECT entity_id FROM catalogue_identities WHERE namespace='tmdb.company'
            AND external_id=ANY(CAST(:members AS text[]))""")
    department = """(SELECT attributes->>'known_for_department'
                     FROM catalogue_entities WHERE id=s.entity_id)""" if kind == 'people' else 'NULL'
    return text(f"""
        WITH candidates AS MATERIALIZED ({' UNION '.join(branches)})
        SELECT s.entity_id,s.kind,s.name,s.image_url,s.work_count,s.actor_count,s.staff_count,s.roles,
               s.game_work_count,s.game_actor_count,s.game_staff_count,s.game_roles,
               {department} AS department,
               (SELECT external_id FROM catalogue_identities WHERE entity_id=s.entity_id
                AND s.kind='organization' AND namespace='tmdb.company'
                ORDER BY external_id LIMIT 1) AS tmdb_id,
               {'' if mode in ('stem','similar') else 'NULL AS '}search_text
        FROM candidates c JOIN catalogue_contributor_search s USING(entity_id)
    """)


_INDEXED_NAME_FIELDS = (
    'entity_id', 'kind', 'name', 'image_url', 'work_count', 'actor_count',
    'staff_count', 'roles', 'game_work_count', 'game_actor_count',
    'game_staff_count', 'game_roles', 'department', 'tmdb_id', 'search_text',
    'typo_similarity',
)


async def indexed_names(db, term, kind, domain, *, preview=False):
    from core import local_search_ram
    from core.contributor_search import _local_search_slots

    cache_key = local_search_ram.make_key(
        db, 'contrib_names', (term or '').strip().casefold(), kind, domain, bool(preview),
    )

    def _serialize(result_rows):
        serialized = []
        for r in result_rows:
            item = {}
            for field in _INDEXED_NAME_FIELDS:
                if hasattr(r, field):
                    item[field] = getattr(r, field)
            serialized.append(item)
        return serialized

    async def _build_serialized():
        members = matching_studio_members(term) if kind in ('all','studio') and domain != 'game' else ()
        async def lookup(value, mode):
            branded = mode == 'literal' and bool(members)
            value, upper = prefix_bounds(value)
            pattern = value.replace('!', '!!').replace('%', '!%').replace('_', '!_')
            sql = name_query(kind, domain, min(5, len(value)), mode, branded, preview, ' ' in value)
            return (await db.execute(sql, dict(term=value, bucket=value[:4], upper=upper,
                pattern='%'+pattern+'%', members=[str(i) for i in members]))).all()

        def retain(batch):
            return [SimpleNamespace(**row._mapping,
                        typo_similarity=SequenceMatcher(None, search_normalize(term), search_normalize(row.name)).ratio())
                    for row in batch if matches_partial(term,row.search_text)]

        async with _local_search_slots:
            rows = await lookup(term, 'literal')
            if not rows:
                trimmed = term.rstrip('.')
                if trimmed != term and len(trimmed) >= 2:
                    rows = await lookup(trimmed, 'literal')
            # A common first name alone can fill the entire stem window.
            # Include the surname prefix even when another person matches literally.
            given, _, surname = term.rpartition(' ')
            if (given and len(surname) >= 5 and kind != 'studio'
                    and (not rows or any(row.kind == 'person' for row in rows))):
                seen = {row.entity_id for row in rows}
                nearby = await lookup(given + ' ' + surname[:3], 'stem')
                rows.extend(row for row in retain(nearby)
                            if row.entity_id not in seen and row.kind == 'person'
                            and matches_partial(term, row.name))
            if rows or len(term) < 3:
                return _serialize(rows)
            fuzzy = len(term) >= 5 and normalized(term)
            if fuzzy:
                rows = retain(await lookup(term[:max(3,min(len(term)//2,6))], 'stem'))
                if rows:
                    return _serialize(rows)
            if preview:
                return []
            rows = await lookup(term, 'contains')
            if rows or not fuzzy:
                return _serialize(rows)
            return _serialize(retain(await lookup(term, 'similar')))

    serialized = await local_search_ram.get_or_build(cache_key, _build_serialized)
    return [SimpleNamespace(**row) for row in serialized]


# The name index bounds the roots before any work reads. Resolve aliases at
# delivery so a reviewed split or merge needs no rewrite of historical credits.
_WITNESSES = text("""
WITH roots AS (
    SELECT DISTINCT unnest(CAST(:ids AS integer[])) AS id
), facts AS (
    SELECT r.id, CASE WHEN p.kind='organization' THEN 'studio'
        WHEN c.section='actor' THEN 'actor' ELSE 'staff' END AS section,
        w.work_id, w.popularity, w.votes, w.released, c.person_popularity, c.credit_id
    FROM roots r
    JOIN catalogue_entities p ON coalesce(p.canonical_person_id,p.canonical_company_id,p.id)=r.id
    JOIN contributor_search_credit c ON c.contributor_id=p.id
    JOIN contributor_search_work w ON w.work_id=c.work_id
    WHERE ((p.kind='organization' AND c.section='producer'
                AND w.popularity >= :minimum AND w.released > '0000' AND w.released <= :today)
        OR (p.kind='person' AND NOT c.studio_only AND NOT (w.movie AND c.series_only)))
      AND (:anime OR NOT w.anime)
      AND NOT (w.categories && CAST(:excluded AS integer[]))
      AND (NOT w.movie OR w.runtime IS NULL OR w.runtime >= :runtime)
      AND NOT EXISTS (SELECT 1 FROM catalogue_legacy_links l JOIN media m ON m.id=l.media_id
                      WHERE l.entity_id=w.work_id AND m.adult)
)
SELECT id, section, count(DISTINCT work_id) AS works, max(released) AS latest,
    max(popularity) AS reach, max(votes) AS votes,
    (array_agg(person_popularity ORDER BY credit_id DESC)
       FILTER (WHERE person_popularity IS NOT NULL))[1] AS popularity
FROM facts GROUP BY id,section
""")


async def witnesses(db, ids, policy):
    if not ids:
        return {}
    filters = policy['filters']
    result = {}
    if (filters['min_runtime'] == 30 and sorted(filters['excluded_genres']) == default_excluded_categories()
            and policy['studio_filters']['min_popularity'] == DEFAULT_MIN_POPULARITY):
        ids = set(ids)
        ready = await db.execute(text("""
            SELECT r.entity_id,r.facts FROM contributor_rank r
            WHERE r.entity_id=ANY(CAST(:ids AS integer[]))
              AND (r.valid_until IS NULL OR r.valid_until>:today)
              AND NOT EXISTS (SELECT FROM contributor_rank_dirty d WHERE d.entity_id=r.entity_id)
        """), {'ids':sorted(ids), 'today':date.today().isoformat()})
        suffix = '+anime' if policy['show_anime'] else ''
        for row in ready:
            ids.remove(row.entity_id)  # An empty summary is a verified negative.
            for section in ('actor', 'staff', 'studio'):
                data = row.facts.get(section + suffix)
                if data:
                    result[row.entity_id, section] = SimpleNamespace(
                        works=data[0], latest=data[1], reach=data[2], votes=data[3], popularity=data[4])
        if not ids:
            return result
    rows = await db.execute(_WITNESSES, dict(
        ids=sorted(ids), today=date.today().isoformat(),
        minimum=policy['studio_filters']['min_popularity'], anime=policy['show_anime'],
        excluded=filters['excluded_genres'], runtime=filters['min_runtime'] or 0))
    result.update(((r.id, r.section), r) for r in rows)
    return result


def recognition(facts):
    # Observed TMDB person popularity is a distinct signal from the popularity
    # of a work. Logarithms keep one hit or a long career from dominating.
    score = math.log1p(facts.works) + math.log1p(max(0, facts.reach)) + .35 * math.log1p(facts.votes)
    if facts.popularity is not None:
        score += 3 * math.log1p(facts.popularity)
    return score


def group_studios(rows):
    from core.studio_groups import GROUPS

    groups = {}
    for row in rows:
        native = row.get('_native')
        if not native or len(studio_members(native)) == 1:
            groups[row['key']] = row
            continue
        root = studio_root(native)
        key = f'tmdb:{root}'
        old = groups.get(key)
        if old is None or old['_recognition'] < row['_recognition']:
            aliases = GROUPS.get(root, {}).get('search_names', ())
            groups[key] = {**row, 'key': key, 'name': studio_display_name(root, row['name']),
                           'url': f'/studio/{key}', '_native': root,
                           **({'_search_aliases': aliases} if aliases else {})}
    return list(groups.values())


async def local_results(db, viewer, term, kind, domain, group_people, *, preview=False, policy=None):
    from core import local_search_ram
    from core.contributor_search import KINDS, game_groups, screen_groups, merge_game_matches, ranked_results

    if domain != 'game':
        if policy is None:
            policy = await verification_policy(db, viewer)
        elif 'studio_filters' not in policy:
            # ``quick_local.visibility`` already loaded the viewer policy. Add
            # the fixed studio floor without repeating that request-owned read.
            policy = {
                **policy,
                'studio_filters': {
                    **policy['filters'],
                    'min_popularity': DEFAULT_MIN_POPULARITY,
                },
            }
    else:
        policy = None
    policy_key = (
        (
            bool(policy['show_anime']),
            int(policy['filters']['min_runtime'] or 0),
            tuple(sorted(policy['filters']['excluded_genres'])),
            float(policy['studio_filters']['min_popularity']),
        )
        if policy is not None
        else None
    )
    res_cache_key = local_search_ram.make_key(
        db,
        'contrib_local_results',
        (term or '').strip().casefold(),
        kind,
        domain,
        bool(group_people),
        bool(preview),
        policy_key,
        date.today().isoformat(),
    )
    if res_cache_key is not None:
        cached_res = local_search_ram.get(res_cache_key)
        if cached_res is not None:
            return cached_res or None

    candidates = await indexed_names(db, term, kind, domain, preview=preview)
    groups = {section: [] for section in KINDS}
    if domain != 'game':
        groups = screen_groups((row for row in candidates if row.work_count), kind)
        ids = {int(row['key'].split(':')[1]) for rows in groups.values() for row in rows}
        if ids:
            facts = await witnesses(db, ids, policy)
            for section, rows in groups.items():
                eligible = []
                for row in rows:
                    evidence = facts.get((int(row['key'].split(':')[1]), section))
                    if evidence is None:
                        continue
                    eligible.append({**row, '_works': evidence.works, '_screen_works': evidence.works,
                                     '_role_works': evidence.works, '_latest': evidence.latest,
                                     '_reach': evidence.reach, '_votes': evidence.votes,
                                     '_popularity': evidence.popularity,
                                     '_recognition': recognition(evidence)})
                groups[section] = eligible
            groups['studio'] = group_studios(groups['studio'])
    if domain != 'movies_series':
        games = game_groups((row for row in candidates if row.game_work_count), kind)
        for rows in games.values():
            for row in rows:
                row['_game_works'] = row['_works']
                row['_recognition'] = math.log1p(row['_works'])
        groups = merge_game_matches(groups, games)
    if not any(groups.values()):
        if res_cache_key is not None:
            local_search_ram.set_result(res_cache_key, {}, is_empty=True)
        return None
    results = ranked_results(groups, term, people=group_people)
    if group_people and kind == 'all':
        results['studio'] = ranked_results(groups, term)['studio']
    if not any(results.values()):
        if res_cache_key is not None:
            local_search_ram.set_result(res_cache_key, {}, is_empty=True)
        return None
    payload = {'results': results, 'partial': False, 'unavailable': False,
               'verification_pending': False, 'section_pending': {section: False for section in results},
               **({'game_coverage': 'saved_credits'} if domain != 'movies_series' else {})}
    if res_cache_key is not None:
        local_search_ram.set_result(res_cache_key, payload, is_empty=False)
    return payload
