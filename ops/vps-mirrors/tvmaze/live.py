import os,sys,asyncio
from pathlib import Path
sys.path.append(os.getcwd())
from poll import poll,json,time,FEED,write_json
from acquire import beta_only,HOST,SEP
ROOT=Path('/var/lib/anylist-mirror-tvmaze-v1')
async def run():
    beta_only()
    from core.catalogue_providers import ProviderHTTP
    from core.game_work import Priority, work_context
    from db import AsyncSessionLocal,engine
    client=ProviderHTTP(session_factory=AsyncSessionLocal)
    ids=json.loads((ROOT/'scope.json').read_text())
    starts=[]
    finished=None
    async def get(path):
        nonlocal finished
        if finished is not None:
            await asyncio.sleep(max(0,SEP-(time.monotonic()-finished)))
        print('admit',flush=True)
        if sys.stdin.readline().strip()!='ok':
            raise ValueError('No admission')
        starts.append(time.monotonic())
        response=await client.request('tvmaze','GET',HOST+path,cache=False,attempts=1)
        finished=time.monotonic()
        return response
    try:
        with work_context(Priority.RETRY,'mirror-maintenance'):
            result=await poll(ROOT,ids,get)
        result['min_start_ms']=round(min((b-a for a,b in zip(starts,starts[1:])),default=0)*1000)
        write_json(ROOT/'latest-success.json',result)
        print('result '+json.dumps(result))
    finally:
        await engine.dispose()
if __name__=='__main__':
    try:asyncio.run(run())
    except Exception as exc:
        print('Stopped',type(exc).__name__,file=sys.stderr)
        raise SystemExit(1) from None
