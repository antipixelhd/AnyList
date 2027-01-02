"""Audit owned callbacks, repairing up to three inactive subscriptions per run."""
import asyncio,sys
from pathlib import Path
import httpx
from receive import TYPES,ACTIONS,BASE
from core.catalogue_providers import ProviderHTTP,settings
from db import AsyncSessionLocal,engine
from core.game_work import Priority,work_context
ROOT='https://beta.anylist.win/hooks/igdb/'
API='https://api.igdb.com/v4/'
async def audit():
    # A deliberately closed beta gate must not trigger registration attempts.
    async with httpx.AsyncClient(follow_redirects=False,timeout=10) as client:
        probe=await client.post(ROOT+'games/update',headers={'User-Agent':'IGDB-Webhook-Bot'},json={})
        if probe.headers.get('x-anylist-public-beta')=='OFF':
            print('beta gate off; audit deferred')
            return
        if probe.status_code!=401 or probe.headers.get('x-anylist-public-beta')!='ON':
            raise RuntimeError('unhealthy receiver')
    h=ProviderHTTP(session_factory=AsyncSessionLocal)
    secret=(BASE/'secret').read_text().strip()
    wanted={ROOT+e+'/'+a for e in TYPES for a in ACTIONS}
    with work_context(Priority.RETRY,'mirror-maintenance'):
        auth=await h.request('igdb','POST','https://id.twitch.tv/oauth2/token',cache=False,attempts=1,
            data=dict(client_id=settings.igdb_client_id,client_secret=settings.igdb_client_secret,grant_type='client_credentials'))
        async def call(method,path,**options):
            await asyncio.sleep(1.1)
            return await h.request('igdb',method,API+path,cache=False,attempts=1,
                headers={'Client-ID':settings.igdb_client_id,'Authorization':'Bearer '+auth['access_token']},**options)
        async def check():
            rows=await call('GET','webhooks/')
            if not isinstance(rows,list):
                raise ValueError('invalid response')
            owned={r['url']:r.get('active') for r in rows if r.get('url') in wanted and r.get('secret')==secret}
            missing=wanted-owned.keys()
            inactive=sorted(url for url,state in owned.items() if state is False)
            print('expected',len(wanted),'active',sum(state is True for state in owned.values()),
                  'missing',len(missing),'inactive',[u[len(ROOT):] for u in inactive],flush=True)
            return inactive, all(owned.get(url) is True for url in wanted)
        inactive,ok=await check()
        if inactive:
            for url in inactive[:3]:
                endpoint,operation=url[len(ROOT):].split('/')
                await call('POST',endpoint+'/webhooks/',data=dict(url=url,secret=secret,method=operation))
            _,ok=await check()
        if not ok:
            raise RuntimeError('incomplete coverage')

async def main():
    try:
        await audit()
    finally:
        await engine.dispose()
try:
    asyncio.run(main())
except BaseException as exc:
    print('health deferred',type(exc).__name__,getattr(exc,'code',None))
    sys.exit(1)
