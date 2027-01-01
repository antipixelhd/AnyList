"""One initial TMDB detail acquisition window through the existing transport."""
import asyncio
from collections import Counter
from datetime import datetime, timezone
import json
import sys
import time

from core import tmdb
from core.catalogue_providers import INTERVALS, ProviderError, ProviderHTTP

ENDPOINTS={'movie':'movie','series':'tv'}


async def run():
    work=json.load(sys.stdin)
    if not isinstance(work,list) or not 1<=len(work)<=40:
        raise ValueError('Invalid acquisition window')
    if not tmdb.settings.tmdb_api_key:
        raise ValueError('Missing project credential')
    intervals=[]
    previous=None
    results=Counter()

    async def record_start(_request):
        nonlocal previous
        stamp=time.monotonic()
        if previous is not None:
            intervals.append(stamp-previous)
        previous=stamp

    INTERVALS['tmdb']=1.05
    client=ProviderHTTP().open_client()
    client.event_hooks={'request':[record_start]}
    async with client:
        http=ProviderHTTP(client=client)
        for kind,native in work:
            if kind not in ENDPOINTS or type(native) is not int or native<=0:
                raise ValueError('Invalid typed TMDB queue identity')
            url=f'{tmdb.TMDB_BASE}/{ENDPOINTS[kind]}/{native}'
            appends='external_ids,credits,keywords,'+('release_dates' if kind=='movie' else 'content_ratings')
            try:
                payload=await http.request('tmdb','GET',url,headers=tmdb.get_headers(),
                    params={'append_to_response':appends},cache=False,attempts=1)
            except ProviderError as error:
                if error.code=='not_found':
                    results['not_found']+=1
                    continue
                print('TMDB acquisition stopped:',error.code,file=sys.stderr,flush=True)
                break
            if not isinstance(payload,dict) or payload.get('id')!=native:
                raise ValueError('TMDB response identity differs from requested ID')
            if payload.get('adult') is True:
                results['excluded']+=1
                continue
            stamp=datetime.now(timezone.utc)
            print(json.dumps([kind,native,stamp.isoformat(),payload],separators=(',',':')),flush=True)
            results[kind]+=1
    print(json.dumps(dict(acquisition=results,http_starts=len(intervals)+(previous is not None),
          minimum_start_ms=round(min(intervals)*1000) if intervals else None)),file=sys.stderr,flush=True)


if __name__=='__main__':
    asyncio.run(run())
