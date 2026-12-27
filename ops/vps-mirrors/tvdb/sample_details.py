"""Private TheTVDB extended-record check. Requires a quiet window on the project key."""
from contextlib import closing
import json
import os
from pathlib import Path
import sqlite3
import time

import httpx

from capture import BASE, integer

ROOT = Path(__file__).resolve().parent
ITEM_FIELDS = frozenset('id name slug image year firstAired overview originalCountry originalLanguage '
                       'status genres remoteIds runtime averageRuntime characters seasons episodes companies '
                       'lastUpdated number seasonNumber seriesId type aired'.split())


def select_candidates():
    path = (ROOT / 'capture.sqlite3').as_uri() + '?mode=ro'
    result = {}
    with closing(sqlite3.connect(path, uri=True, timeout=1)) as db:
        for kind in ('movies', 'series'):
            result[kind] = db.execute(
                "SELECT id FROM title_facts WHERE kind=? AND json_type(facts,'$.name')='text' "
                "AND json_extract(facts,'$.image') IS NOT NULL "
                "ORDER BY json_extract(facts,'$.score') DESC,id LIMIT 1", (kind,)).fetchone()[0]
    return result


def detail(request, lane, native):
    response = request('GET', f'/{lane}/{native}/extended')
    entry = response.get('data')
    if response.get('status') != 'success' or not isinstance(entry, dict) or entry.get('id') != native:
        raise ValueError(f'TheTVDB {lane} response identity did not validate')
    return {key:value for key,value in entry.items() if key in ITEM_FIELDS}


def count_credits(row):
    seen = set()
    roles = dict(cast=0, crew_or_other=0)
    for credit in row.get('characters') or []:
        if not isinstance(credit,dict) or not integer(credit.get('id')) or credit['id'] in seen:
            continue
        seen.add(credit['id'])
        if credit.get('type') == 3:
            roles['cast'] += 1
        elif integer(credit.get('type')):
            roles['crew_or_other'] += 1
    return roles


def run():
    starts = []
    pace = 1.05
    candidates = select_candidates()
    with httpx.Client(base_url=BASE,timeout=10,headers={'Accept':'application/json'}) as client:
        def request(method, endpoint, **options):
            if starts:
                time.sleep(max(0,starts[-1]+pace-time.monotonic()))
            starts.append(time.monotonic())
            response = client.request(method,endpoint,**options)
            if response.status_code != 200:
                print(method, 'TheTVDB HTTP', response.status_code, flush=True)
                raise ValueError('Provider returned an unsuccessful status')
            return response.json()

        token = request('POST','/login',json={'apikey':os.environ['TVDB_API_KEY']})['data']['token']
        client.headers['Authorization'] = f'Bearer {token}'
        movie = detail(request,'movies',candidates['movies'])
        series = detail(request,'series',candidates['series'])
        ordered = [item for item in series.get('seasons') or [] if isinstance(item,dict)
                   and item.get('number') == 1 and integer(item.get('id'))]
        preferred = [item for item in ordered if isinstance(item.get('type'),dict)
                     and item['type'].get('type') == 'official']
        seasons = preferred or ordered
        if len(seasons) != 1:
            raise ValueError('Could not establish a unique season order')
        season = detail(request,'seasons',seasons[0]['id'])
        if season.get('seriesId') != series['id'] or season.get('number') != 1:
            raise ValueError('Season parent or number did not validate')
        candidates = [entry for entry in season.get('episodes') or [] if isinstance(entry,dict)
                      and entry.get('number') == 1 and integer(entry.get('id'))]
        if len(candidates) != 1:
            raise ValueError('Could not establish a unique first episode')
        episode = detail(request,'episodes',candidates[0]['id'])
        if episode.get('seriesId') != series['id'] or episode.get('number') != 1:
            raise ValueError('Episode parent or number did not validate')
    facts = dict(movie=movie, series=series, season=season, episode=episode)
    with (ROOT/'extended-sample.json').open('x') as out:
        json.dump(facts,out,sort_keys=True,ensure_ascii=False)
    stats = {kind:dict(genres=len(item.get('genres') or []), external_links=len(item.get('remoteIds') or []),
                       **count_credits(item)) for kind,item in facts.items()}
    stats.update(http_starts=len(starts), min_gap_ms=round(1000*min(b-a for a,b in zip(starts,starts[1:]))))
    print(json.dumps(stats),flush=True)


if __name__ == '__main__':
    try:
        run()
    except Exception as error:
        print('TheTVDB extended check stopped:', type(error).__name__, str(error) if type(error) is ValueError else '', flush=True)
        raise SystemExit(1) from None
