"""Pure provider projections. Names never establish cross-provider identity."""

import re
import math
from datetime import datetime, timezone
from urllib.parse import urlparse
from core.countries import country_codes, game_countries, numeric_country, screen_countries
from core.studio_names import studio_name, studio_attributes
from core.movie_financials import movie_financials
GAME_ARTWORK_VERSION = 7


def _finite_number(value, *, integer=False):
    """Keep search-facing provider numbers typed and finite at ingestion."""
    if isinstance(value, bool) or value is None:
        return None
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(number):
        return None
    if integer:
        return int(number) if number.is_integer() else None
    return number


def _list_of_dicts(value):
    return [item for item in value if isinstance(item, dict)] if isinstance(value, list) else []


def _string_list(value):
    return [item for item in value if isinstance(item, str) and item.strip()] if isinstance(value, list) else []


_SCREEN_NUMBER_FIELDS = {'popularity', 'vote_count', 'vote_average', 'runtime', 'episode_count', 'regular_episode_count'}
_SCREEN_ARRAY_FIELDS = {'genres', 'genre_ids', 'aliases', 'origin_country', 'origin_countries', 'production_countries'}
_SCREEN_DATE_FIELDS = {'release_date', 'first_air_date'}


def normalize_screen_attributes(attributes):
    """Keep the search-facing screen fields in the shapes used by SQL and ranking."""
    if not isinstance(attributes, dict):
        return {}
    result = dict(attributes)
    for field in _SCREEN_NUMBER_FIELDS:
        if field in result:
            value = _finite_number(result[field], integer=field in {'vote_count', 'runtime', 'episode_count', 'regular_episode_count'})
            if value is None:
                result.pop(field, None)
            else:
                result[field] = value
    for field in _SCREEN_ARRAY_FIELDS:
        if field in result and not isinstance(result[field], list):
            result.pop(field, None)
    for field in _SCREEN_DATE_FIELDS:
        if field in result and not isinstance(result[field], str):
            result.pop(field, None)
    return result


PRIMARY = {"movie": "tmdb", "series": "tmdb", "game": "igdb", "book": "hardcover"}


def regular_episode_count(seasons):
    if not isinstance(seasons, list):
        return None
    regular = [s for s in seasons if isinstance(s, dict) and isinstance(s.get("season_number"), int) and s["season_number"] > 0]
    if not regular or not all(isinstance(s.get("episode_count"), int) and not isinstance(s["episode_count"], bool) and s["episode_count"] >= 0 for s in regular):
        return None
    return sum(s["episode_count"] for s in regular)


NAMESPACE_KINDS = {
    "tmdb.movie": {"movie"},
    "tmdb.series": {"series"},
    "tvdb.series": {"series"},
    "tvdb.movie": {"movie"},
    "imdb.title": {"movie", "series", "game"},
    "imdb.person": {"person"},
    "wikidata.item": {"game", "person", "organization", "character"},
    "tmdb.person": {"person"},
    "tvdb.person": {"person"},
    "tmdb.company": {"organization"},
    "tmdb.network": {"organization"},
    "tvdb.company": {"organization"},
    "igdb.game": {"game"},
    "igdb.character": {"character"},
    "igdb.company": {"organization"},
    "igdb.collection": {"game_collection"},
    "igdb.release": {"release"},
    "igdb.game_version": {"release"},
    "rawg.game": {"game"},
    "rawg.developer": {"organization"},
    "rawg.publisher": {"organization"},
    "rawg.release": {"release"},
    "hardcover.book": {"book"},
    "hardcover.author": {"person"},
    "hardcover.publisher": {"organization"},
    "hardcover.character": {"character"},
    "hardcover.edition": {"edition"},
    "hardcover.series": {"book_series"},
    "openlibrary.book": {"book"},
    "openlibrary.edition": {"edition"},
    "openlibrary.author": {"person"},
    "isbn.10": {"edition"},
    "isbn.13": {"edition"},
    "steam.app": {"game"},
    "itad.game": {"game"},
}


def identity(namespace, value):
    return {"namespace": namespace, "external_id": str(value)}


def image(value):
    if not value:
        return None
    if isinstance(value, dict):
        value = value.get("url")
    if not isinstance(value, str):
        return None
    if value.startswith("//"):
        value = "https:" + value
    # Untrusted metadata URLs must never become executable browser links.
    return value if urlparse(value).scheme == "https" else None


def steam_app(url):
    parsed = urlparse(url or "")
    if parsed.scheme != "https" or parsed.hostname != "store.steampowered.com":
        return None
    match = re.match(r"^/app/([1-9][0-9]*)(?:/|$)", parsed.path)
    return match.group(1) if match else None


def isbn(value, length):
    value = re.sub(r"[\s-]", "", str(value or "")).upper()
    if length == 10 and re.fullmatch(r"[0-9]{9}[0-9X]", value):
        return (
            value
            if sum((10 - i) * (10 if c == "X" else int(c)) for i, c in enumerate(value))
            % 11
            == 0
            else None
        )
    if length == 13 and re.fullmatch(r"97[89][0-9]{10}", value):
        return (
            value
            if sum(int(c) * (1 if i % 2 == 0 else 3) for i, c in enumerate(value)) % 10
            == 0
            else None
        )
    return None


def date(value):
    if not value:
        return None
    if isinstance(value, (int, float)):
        return datetime.fromtimestamp(value, timezone.utc).date().isoformat()
    return str(value)[:10]


def entity(
    kind, namespace, raw, name=None, description=None, artwork=None, attributes=None
):
    return {
        "kind": kind,
        "identities": [identity(namespace, raw["id"])],
        "name": name
        or raw.get("name")
        or raw.get("title")
        or f"{namespace}:{raw['id']}",
        "description": description,
        "image_url": image(artwork),
        "attributes": attributes or {},
    }


def document(work):
    return {
        "work": work,
        "credits": [],
        "characters": [],
        "editions": [],
        "releases": [],
        "relationships": [],
        "coverage": {},
    }


def normalize_tmdb(raw, kind):
    doc = document(
        entity(
            kind,
            f"tmdb.{kind}",
            raw,
            name=raw.get("title") or raw.get("name"),
            description=raw.get("overview"),
            artwork="https://image.tmdb.org/t/p/original" + raw["poster_path"]
            if raw.get("poster_path")
            else None,
            attributes={
                "release_date": raw.get("release_date") or raw.get("first_air_date"),
                "runtime": _finite_number(raw.get("runtime"), integer=True),
                **({'adult': raw['adult']} if isinstance(raw.get('adult'), bool) else {}),
                **(movie_financials(raw) if kind == 'movie' else {}),
                **({"vote_count": _finite_number(raw.get("vote_count"), integer=True)} if _finite_number(raw.get("vote_count"), integer=True) is not None else {}),
                **({"vote_average": _finite_number(raw.get("vote_average"))} if _finite_number(raw.get("vote_average")) is not None else {}),
                **({"popularity": _finite_number(raw.get("popularity"))} if _finite_number(raw.get("popularity")) is not None else {}),
                "original_title": raw.get("original_title") or raw.get("original_name"),
                "origin_countries": _string_list(raw.get("origin_country")),
                "production_countries": [
                    c.get("iso_3166_1") for c in raw.get("production_countries", [])
                    if isinstance(c, dict) and isinstance(c.get("iso_3166_1"), str)
                ],
                "genres": _list_of_dicts(raw.get("genres")),
                "episode_count": _finite_number(raw.get("number_of_episodes"), integer=True),
                "episode_run_time": [_finite_number(v, integer=True) for v in raw.get("episode_run_time", [])
                                     if _finite_number(v, integer=True) is not None] if isinstance(raw.get("episode_run_time"), list) else [],
                "original_language": raw.get("original_language"),
                "regular_episode_count": regular_episode_count(raw.get("seasons")),
                **screen_countries(raw),
            },
        )
    )
    ids = raw.get("external_ids") or {}
    if ids.get("imdb_id") or raw.get("imdb_id"):
        doc["work"]["identities"].append(
            identity("imdb.title", ids.get("imdb_id") or raw["imdb_id"])
        )
    if kind == "series" and ids.get("tvdb_id"):
        doc["work"]["identities"].append(identity("tvdb.series", ids["tvdb_id"]))
    credits = raw.get("aggregate_credits") or raw.get("credits") or {}
    for group in ("cast", "crew"):
        for p in credits.get(group) or []:
            if not p.get("id"):
                continue
            person = entity(
                "person",
                "tmdb.person",
                p,
                artwork="https://image.tmdb.org/t/p/original" + p["profile_path"]
                if p.get("profile_path")
                else None,
                description=p.get("biography"),
                attributes={k: p[k] for k in ("birthday", "deathday", "place_of_birth", "known_for_department") if p.get(k)},
            )
            roles = p.get("roles") if group == "cast" else p.get("jobs")
            for r in roles or [p]:
                job = r.get("job") or ("Actor" if group == "cast" else None)
                role = (
                    {
                        "Actor": "actor",
                        "Director": "director",
                        "Writer": "writer",
                        "Screenplay": "writer",
                        "Story": "writer",
                        "Teleplay": "writer",
                        "Producer": "producer",
                        "Executive Producer": "producer",
                    }.get(job, "contributor")
                    if job is not None
                    else None
                )
                doc["credits"].append(
                    {
                        "contributor": person,
                        "role": role,
                        "role_label": job,
                        "character_label": r.get("character"),
                        "source_key": r.get("credit_id")
                        or p.get("credit_id")
                        or f"{p['id']}:{job}:{r.get('character', '')}",
                        "scope": "series_aggregate"
                        if raw.get("aggregate_credits")
                        else "title",
                        "position": p.get("order"),
                        "attributes": {k: value for k, value in {
                            "episode_count": r.get("episode_count"),
                            "total_episode_count": p.get("total_episode_count"),
                            "popularity": p.get("popularity"),
                            "department": p.get("department"),
                        }.items() if value is not None},
                    }
                )
    for p in raw.get("created_by") or []:
        if p.get("id"):
            doc["credits"].append({"contributor": entity("person", "tmdb.person", p,
                artwork="https://image.tmdb.org/t/p/original" + p["profile_path"] if p.get("profile_path") else None),
                "role": "writer", "role_label": "Creator", "source_key": f"created_by:{p['id']}"})
    for field, namespace, role in [
        ("production_companies", "tmdb.company", "producer"),
        ("networks", "tmdb.network", "broadcaster"),
    ]:
        for p in raw.get(field) or []:
            doc["credits"].append(
                {
                    "contributor": entity(
                        "organization",
                        namespace,
                        p,
                        name=studio_name(p.get('name')),
                        artwork="https://image.tmdb.org/t/p/original" + p["logo_path"]
                        if p.get("logo_path")
                        else None,
                        attributes=studio_attributes(p),
                    ),
                    "role": role,
                    "source_key": f"{field}:{p['id']}",
                }
            )
    doc["coverage"] = {
        "credits": "series_aggregate" if raw.get("aggregate_credits") else "title",
        "credits_complete": all(isinstance(credits.get(group), list) for group in ("cast", "crew"))
            and isinstance(raw.get("production_companies"), list)
            and (kind == "movie" or (isinstance(raw.get("created_by"), list) and bool(raw.get("aggregate_credits")))),
        "characters": "role_labels_only",
    }
    for r in (raw.get("recommendations") or {}).get("results", []):
        if r.get("id"):
            doc["relationships"].append(
                {
                    "target": entity(kind, f"tmdb.{kind}", r,
                        artwork=f'https://image.tmdb.org/t/p/w500{r["poster_path"]}' if r.get('poster_path') else None,
                        attributes={'release_date':r.get('release_date') or r.get('first_air_date'), 'adult':bool(r.get('adult')),
                                    **{k: r[k] for k in ('vote_count', 'vote_average', 'runtime', 'genres', 'genre_ids') if r.get(k) is not None}}),
                    "relation": "recommendation",
                }
            )
    from core.principal_credits import project_selection
    return project_selection(doc)


def normalize_tvdb(raw, kind="series"):
    from core.person_identities import tvdb_person_ids
    release = raw.get("firstAired") or raw.get("first_release") or raw.get("releaseDate")
    if isinstance(release, dict):
        release = release.get("date")
    doc = document(
        entity(
            kind,
            f"tvdb.{kind}",
            raw,
            description=raw.get("overview"),
            artwork=raw.get("image"),
            attributes={
                "release_date": release,
                **({"aliases": sorted({
                    a["name"] for a in raw["aliases"]
                    if isinstance(a, dict) and isinstance(a.get("name"), str) and a["name"].strip()
                })} if isinstance(raw.get("aliases"), list) else {}),
                "origin_countries": country_codes(raw.get("originalCountry")),
                **screen_countries({"origin_country": country_codes(raw.get("originalCountry"))}),
                "original_language": raw.get("originalLanguage"),
                "runtime": raw.get("runtime") if kind == "movie" else None,
                "episode_run_time": [raw["averageRuntime"]] if kind == "series" and raw.get("averageRuntime") else None,
                "genres": raw.get("genres"),
            },
        )
    )
    for x in raw.get("remoteIds") or []:
        ns = {"TheMovieDB.com": f"tmdb.{kind}", "IMDB": "imdb.title"}.get(
            x.get("sourceName")
        )
        if ns and x.get("id"):
            doc["work"]["identities"].append(identity(ns, x["id"]))
    for p in raw.get("characters") or []:
        pid = p.get("peopleId") or p.get("personId")
        if not pid:
            continue
        person = entity(
            "person",
            "tvdb.person",
            {"id": pid, "name": p.get("personName")},
            artwork=p.get("personImgURL"),
        )
        profile = (raw.get("_people") or {}).get(str(pid)) or {}
        if str(profile.get('id', pid)) == str(pid):
            person["identities"].extend(identity(ns, value) for ns, value in tvdb_person_ids(profile).items())
        doc["credits"].append(
            {
                "contributor": person,
                "role": ("actor" if p["type"] == 3 else "contributor")
                if p.get("type") is not None
                else None,
                "role_label": p.get("peopleType"),
                "character_label": p.get("name"),
                "character_image_url": image(p.get("image")) or (
                    "https://artworks.thetvdb.com/" + p["image"].lstrip("/")
                    if isinstance(p.get("image"), str) and p["image"] and not re.match(r"^[a-zA-Z][a-zA-Z0-9+.-]*:", p["image"]) else None
                ),
                "source_key": str(p["id"]),
                "position": p.get("sort"),
                "attributes": {"featured": p["isFeatured"]} if type(p.get("isFeatured")) is bool else {},
            }
        )
        # TVDB Character records are title/performer associations, not global
        # fictional identities. Role artwork belongs to this credit.
    companies = raw.get("companies") or []
    if isinstance(companies, dict):
        labels = {"studio": "Studio", "network": "Network", "production": "Production Company", "distributor": "Distributor"}
        companies = [{**p, "companyType": p.get("companyType") if isinstance(p.get("companyType"), dict) else {"companyTypeName": labels.get(group, group)}}
                     for group, rows in companies.items() for p in rows or [] if isinstance(p, dict)]
    for p in companies:
        company_type = p.get("companyType")
        label = company_type.get("companyTypeName", "") if isinstance(company_type, dict) else ""
        role = {
            "Network": "broadcaster",
            "Production Company": "producer",
            "Studio": "producer",
            "Distributor": "distributor",
        }.get(label, "contributor")
        profile = (raw.get('_companies') or {}).get(str(p.get('id')), {})
        company = entity('organization', 'tvdb.company', p, name=studio_name(p.get('name')),
                         attributes=studio_attributes({**p, **profile}))
        external_ids = {str(item.get('id')) for item in (profile or p).get('remoteIds') or []
                        if item.get('sourceName') == 'TheMovieDB.com' and str(item.get('id', '')).isdecimal()
                        and 0 < int(item['id']) <= 2147483647}
        if len(external_ids) == 1:
            company['identities'].append(identity('tmdb.company', external_ids.pop()))
        doc["credits"].append(
            {
                "contributor": company,
                "role": role,
                "role_label": label,
                "source_key": f"company:{p['id']}:{role}",
            }
        )
    doc["coverage"] = {"characters": "title_performer_associations_only"}
    from core.principal_credits import project_selection
    return project_selection(doc)


def game_artwork(raw):
    gallery, scenes = [], []
    # IGDB still reports some standalone logos only in the legacy type field.
    # Screenshots have no promotional/gameplay classification in the API.
    priorities={2:0,3:1,1:2,4:3,16:4}
    for field in ('artworks','screenshots'):
        for position,row in enumerate(raw.get(field) or []):
            if not isinstance(row,dict) or row.get('animated'):continue
            kind=row.get('image_type')
            if kind in (5,6,7,8,9,10,11,12,13,14,15):continue
            if kind is None and row.get('artwork_type') in (5,6,7,14):continue
            width,height=(row.get(key) for key in ('width','height'))
            if all(type(value) is int and value>0 for value in (width,height)) and max(width,height)<256:continue
            url=image(row)
            if not url:continue
            priority=priorities.get(kind,2) if field=='artworks' else 5
            gallery.append((priority,position,url))
            # Wide key art and Steam-shaped banners are valid hero candidates.
            if all(type(value) is int and value>0 for value in (width,height)) and width>=640 and 1.25<=width/height<=4:
                scenes.append((priority,-width*height,position,url))
    ordered=list(dict.fromkeys(row[-1] for row in sorted(scenes)))
    return {'artwork':list(dict.fromkeys(row[-1] for row in sorted(gallery))),
            'scene_artwork':ordered,'artwork_policy_version':GAME_ARTWORK_VERSION}


def igdb_steam_identities(raw):
    return [identity('steam.app', x['uid']) for x in raw.get('external_games') or []
            if isinstance(x, dict)
            and (x.get('external_game_source') or {}).get('name') == 'Steam'
            and steam_app(x.get('url')) == str(x.get('uid'))]


def igdb_version_release(version):
    """Keep edition-specific store evidence on the release, separate from the base app."""
    apps = igdb_steam_identities(version)
    return {'entity': entity('release', 'igdb.game_version', version,
                attributes={'source_identity_candidates': apps} if apps else {}),
            'platform_namespace': 'igdb.version', 'platform_id': str(version['id'])}


def normalize_igdb(raw):
    from core.game_content import erotic_game
    from core.game_release_dates import game_release, release, timestamp_day
    from core.game_store_source import igdb_age_ratings
    from core.game_types import igdb_game_class, platform_group, game_platforms, mobile_only
    doc = document(
        entity(
            "game",
            "igdb.game",
            raw,
            description=raw.get("summary"),
            artwork=raw.get("cover"),
            attributes={
                "game_class": igdb_game_class(raw),
                **{k: raw[k] for k in ('rating_count', 'hypes')
                   if type(raw.get(k)) is int and 0 <= raw[k] < 2**31},
                **({'total_rating': raw['total_rating']} if type(raw.get('total_rating')) in (int, float)
                   and 0 <= raw['total_rating'] <= 100 else {}),
                "alternative_names": sorted({
                    a['name'].strip() for key in ('alternative_names', 'game_localizations')
                    for a in raw.get(key) or () if isinstance(a, dict)
                    and isinstance(a.get('name'), str) and a['name'].strip() and a['name'] != raw.get('name')
                }),
                **({'is_erotic': erotic_game(raw)} if 'themes' in raw else {}),
                **({'mobile_only':mobile_only(raw),'platform_evidence':raw['platforms']}
                   if raw.get('platforms') else {}),
                "age_ratings": igdb_age_ratings(raw.get('age_ratings')),
                "igdb_id": str(raw['id']),
                "igdb_slug": raw.get('slug'),
                "game_type": raw.get("game_type"),
                "platforms": [{"id": str(p['id']), "name": p.get('name'), "group": platform_group(p)}
                              for p in game_platforms(raw)],
                **game_release(raw),
                "genres": [g['name'] for g in raw.get('genres') or [] if isinstance(g,dict) and isinstance(g.get('name'),str)],
                "genre_filters": {g['name'].casefold():f"igdb.genre:{g['id']}" for g in raw.get('genres') or []
                    if isinstance(g,dict) and isinstance(g.get('name'),str) and type(g.get('id')) is int and g['id']>0},
                **(game_artwork(raw) if raw.get('artworks') or raw.get('screenshots') else {}),
                **game_countries(raw),
            },
        )
    )
    first_day = timestamp_day(raw.get('first_release_date'))
    if first_day:
        doc['work']['attributes']['igdb_first_release_day'] = first_day.isoformat()
    parent = raw.get('parent_game')
    parent_id = parent.get('id') if isinstance(parent, dict) else parent
    if igdb_game_class(raw) in ('remake', 'remaster', 'expanded_game') and type(parent_id) is int:
        doc['work']['attributes']['igdb_parent_game'] = str(parent_id)
    doc['work']['identities'].extend(igdb_steam_identities(raw))
    for p in raw.get("involved_companies") or []:
        c = p.get("company")
        if not isinstance(c, dict):
            continue
        for role in ("developer", "publisher", "supporting", "porting"):
            if p.get(role):
                doc["credits"].append(
                    {
                        "contributor": entity(
                            "organization",
                            "igdb.company",
                            c,
                            description=c.get("description"),
                            artwork=c.get("logo"),
                            attributes={"countries": [code] if (code := numeric_country(c.get("country"))) else []},
                        ),
                        "role": role,
                        "source_key": f"{p['id']}:{role}",
                    }
                )
    for p in raw.get("_characters") or []:
        doc["characters"].append(
            {
                "character": entity(
                    "character",
                    "igdb.character",
                    p,
                    description=p.get("description"),
                    artwork=p.get("mug_shot"),
                )
            }
        )
    for r in raw.get("release_dates") or []:
        platform = r.get("platform")
        if not isinstance(platform, dict):
            continue
        e = entity(
            "release",
            "igdb.release",
            r,
            name=f"{raw['name']} — {platform.get('name', platform['id'])}",
            attributes={**release(r),'release_status':(r.get('status') or {}).get('name')},
        )
        doc["releases"].append(
            {
                "entity": e,
                "platform_namespace": "igdb.platform",
                "platform_id": str(platform["id"]),
                "platform_name": platform.get("name"),
                "region": str(r.get("region")) if r.get("region") else None,
                "release_date": release(r)['release_date'],
            }
        )
    for field, rel in [
        ("dlcs", "dlc"),
        ("expansions", "expansion"),
        ("standalone_expansions", "standalone_expansion"),
        ("remakes", "remake"),
        ("remasters", "remaster"),
        ("expanded_games", "version"),
        ("ports", "port"),
        ("similar_games", "recommendation"),
    ]:
        for r in raw.get(field) or []:
            if not isinstance(r, dict):
                r = {"id": r}
            if mobile_only(r):
                continue
            parent = r.get("version_parent")
            if rel in ('remake', 'remaster', 'version'):
                linked = r.get('parent_game')
                linked = linked.get('id') if isinstance(linked, dict) else linked
                if parent or (linked and linked != raw['id']):
                    continue
                if rel == 'version' and igdb_game_class(r) != 'expanded_game':
                    continue
            target = (
                entity(
                    "game",
                    "igdb.game",
                    parent if isinstance(parent, dict) else {"id": parent},
                    description=parent.get('summary') if isinstance(parent,dict) else None,
                    artwork=parent.get('cover') if isinstance(parent, dict) else None,
                    attributes={**game_release(parent),
                                **({'game_class': igdb_game_class(parent)} if parent.get('game_type') is not None else {})} if isinstance(parent, dict) else {},
                )
                if parent
                else entity("game", "igdb.game", r, description=r.get('summary'),artwork=r.get('cover'), attributes={
                    **game_release(r),
                    **({'igdb_first_release_day': first.isoformat()}
                       if (first := timestamp_day(r.get('first_release_date'))) else {}),
                    **({'game_class': igdb_game_class(r)} if r.get('game_type') is not None else {})})
            )
            if parent:
                target["identities"].append(identity("igdb.game", r["id"]))
            doc["relationships"].append(
                {
                    "target": target,
                    "relation": rel,
                    "reverse": rel != "recommendation",
                    **({'attributes': {'edition_type': 'expanded_game', 'source_active': True}}
                       if rel == 'version' else {}),
                }
            )
    for r in raw.get("collections") or []:
        if isinstance(r, dict):
            doc["relationships"].append(
                {
                    "target": entity("game_collection", "igdb.collection", r),
                    "relation": "series_member",
                }
            )
    parent = raw.get("parent_game")
    relation = {kind:kind for kind in ('dlc','expansion','update','episode','standalone_expansion','remake','remaster','port')}.get(igdb_game_class(raw))
    if (isinstance(parent, dict) and parent.get('name') and not raw.get('version_parent')
            and igdb_game_class(raw) == 'expanded_game' and not mobile_only(raw)):
        doc['relationships'].append({
            'target': entity('game', 'igdb.game', parent, attributes={'game_class': igdb_game_class(parent)}),
            'relation': 'version', 'attributes': {'edition_type': 'expanded_game', 'source_active': True},
        })
    if isinstance(parent, dict) and relation:
        doc["relationships"].append(
            {"target": entity("game", "igdb.game", parent, attributes={
                'game_class': igdb_game_class(parent)} if parent.get('game_type') is not None else {}), "relation": relation}
        )
    doc["coverage"] = raw.get("_coverage", {})
    return doc


def normalize_rawg(raw):
    doc = document(
        entity(
            "game",
            "rawg.game",
            raw,
            description=raw.get("description_raw"),
            artwork=raw.get("background_image"),
            attributes={
                "release_date": raw.get("released"),
                "genres": raw.get("genres"),
                "metacritic": raw.get("metacritic"),
            },
        )
    )
    for x in raw.get("_stores") or []:
        app = steam_app(x.get("url"))
        if app:
            doc["work"]["identities"].append(identity("steam.app", app))
    for field, role in [("developers", "developer"), ("publishers", "publisher")]:
        for p in raw.get(field) or []:
            doc["credits"].append(
                {
                    "contributor": entity(
                        "organization",
                        f"rawg.{role}",
                        p,
                        artwork=p.get("image_background"),
                    ),
                    "role": role,
                    "source_key": f"{role}:{p['id']}",
                }
            )
    for r in raw.get("platforms") or []:
        p = r.get("platform") or {}
        if not p.get("id"):
            continue
        e = entity(
            "release",
            "rawg.release",
            {
                "id": f"{raw['id']}:{p['id']}",
                "name": f"{raw['name']} — {p.get('name')}",
            },
        )
        doc["releases"].append(
            {
                "entity": e,
                "platform_namespace": "rawg.platform",
                "platform_id": str(p["id"]),
                "platform_name": p.get("name"),
                "release_date": r.get("released_at"),
            }
        )
    doc["coverage"] = {
        "characters": "unavailable",
        "people": "not_ingested",
        "stores": raw.get("_stores_complete", False),
    }
    return doc


def normalize_hardcover(raw):
    doc = document(
        entity(
            "book",
            "hardcover.book",
            raw,
            name=raw.get("title"),
            description=raw.get("description"),
            artwork=raw.get("cached_image"),
            attributes={
                "release_date": raw.get("release_date"),
                "pages": raw.get("pages"),
            },
        )
    )
    for c in (raw.get("_contributions") or []) + (
        raw.get("_edition_contributions") or []
    ):
        p = c.get("author")
        if not p:
            continue
        label = (c["contribution"] or "Author") if "contribution" in c else None
        role = (
            {
                "author": "author",
                "narrator": "narrator",
                "translator": "translator",
                "illustrator": "illustrator",
                "editor": "editor",
            }.get(label.lower(), "contributor")
            if label is not None
            else None
        )
        credit = {
            "contributor": entity(
                "person",
                "hardcover.author",
                p,
                description=p.get("bio"),
                artwork=p.get("cached_image"),
            ),
            "role": role,
            "role_label": label,
            "source_key": str(c["id"]),
        }
        if c in (raw.get("_edition_contributions") or []):
            credit.update(
                edition_identity=identity("hardcover.edition", c["contributable_id"]),
                scope="edition",
            )
        doc["credits"].append(credit)
    for c in raw.get("_characters") or []:
        p = c.get("character")
        if p:
            doc["characters"].append(
                {
                    "character": entity(
                        "character",
                        "hardcover.character",
                        p,
                        description=p.get("biography"),
                        artwork=p.get("_image"),
                    ),
                    "attributes": {
                        "spoiler": c.get("spoiler"),
                        "only_mentioned": c.get("only_mentioned"),
                    },
                }
            )
    for c in raw.get("_series") or []:
        p = c.get("series")
        if p:
            doc["relationships"].append(
                {
                    "target": entity(
                        "book_series",
                        "hardcover.series",
                        p,
                        description=p.get("description"),
                    ),
                    "relation": "series_member",
                    "attributes": {
                        "position": c.get("position"),
                        "compilation": c.get("compilation"),
                    },
                }
            )
    for p in raw.get("_editions") or []:
        e = entity(
            "edition",
            "hardcover.edition",
            p,
            name=p.get("title") or raw.get("title"),
            artwork=p.get("cached_image"),
        )
        for length in (10, 13):
            value = isbn(p.get(f"isbn_{length}"), length)
            if value:
                e["identities"].append(identity(f"isbn.{length}", value))
        publisher = p.get("publisher")
        doc["editions"].append(
            {
                "entity": e,
                "publisher": entity("organization", "hardcover.publisher", publisher)
                if publisher
                else None,
                "release_date": p.get("release_date"),
                "format": str(p["edition_format"]) if p.get("edition_format") else None,
                "language": (p.get("language") or {}).get("code2"),
                "pages": p.get("pages"),
            }
        )
    doc["coverage"] = raw.get("_coverage", {})
    return doc
