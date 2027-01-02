"""Private, beta-scoped transport. Only typed TMDB paths are accepted."""
import asyncio,json,sys,time,os,re
from datetime import datetime,timezone
from core import tmdb
from core.catalogue_providers import ProviderHTTP,ProviderError,INTERVALS

async def main():
    if not tmdb.settings.tmdb_api_key:raise ValueError('Missing project key')
    INTERVALS['tmdb']=.034
    async with ProviderHTTP.open_client() as client:
        http=ProviderHTTP(client=client)
        for line in sys.stdin:
            path,params=json.loads(line)
            if path not in ('/discover/movie','/discover/tv') or not set(params)<={'page','vote_count.gte','vote_count.lte',
                'include_adult','include_video','include_null_first_air_dates','sort_by'} or params['vote_count.gte']<250:
                raise ValueError('bad discover request')
            try:
                stamp=datetime.now(timezone.utc).isoformat()
                data=await http.request('tmdb','GET',tmdb.TMDB_BASE+path,params=params,
                    headers=tmdb.get_headers(),cache=False,attempts=1)
                result=dict(data=data,observed=stamp)
            except ProviderError as exc:
                result=dict(error=exc.code,delay=exc.retry_after)
            except Exception:
                result=dict(error='transport',delay=60)
            print(json.dumps(result,separators=(',',':')),flush=True)
if __name__=='__main__':asyncio.run(main())
