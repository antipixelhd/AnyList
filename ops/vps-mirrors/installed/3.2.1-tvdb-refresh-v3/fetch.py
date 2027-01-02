"""One bounded beta TVDB transport. No retries inside a batch."""
import asyncio,json,os,sys,time
from email.utils import parsedate_to_datetime
from datetime import datetime,timezone
import httpx
BASE='https://api4.thetvdb.com/v4'
def cooldown(header,now):
    try:
        delay=float(header) if header.isnumeric() else parsedate_to_datetime(header).timestamp()-now
        return max(60,delay+1)
    except (ValueError,TypeError,OverflowError,AttributeError):return 60
class Gate:
    def __init__(self,slow=False):
        self.lock=asyncio.Lock()
        self.interval=.15 if slow else .068
        self.starts=[]
        self.halt=False
    async def acquire(self):
        async with self.lock:
            while self.starts and (delay:=self.starts[-1]+self.interval-time.monotonic())>0:
                await asyncio.sleep(delay)
            if self.halt:return False
            self.starts.append(time.monotonic())
            return True
    def report(self):
        return dict(calls=len(self.starts),peak=max((sum(t<=n<t+1 for n in self.starts) for t in self.starts),default=0),
            min_ms=round(min((b-a for a,b in zip(self.starts,self.starts[1:])),default=0)*1000,3))
def send(payload):
    print(json.dumps(payload,separators=(',',':'),allow_nan=False),flush=True)
async def run(client,key,jobs,slow=False):
    gate=Gate(slow)
    async def request(method,path,**options):
        if not await gate.acquire():return None
        try:
            response=await client.request(method,BASE+path,**options)
        except httpx.TransportError:
            gate.halt=True
            send({'stop':'transport','delay':60})
            return None
        if response.status_code==429:
            gate.halt=True
            send({'stop':'throttle','delay':cooldown(response.headers.get('Retry-After'),time.time())})
            return None
        if response.status_code not in (200,404):
            gate.halt=True
            send({'stop':'http_'+str(response.status_code),'delay':120})
            return None
        return response
    async def one(job):
        kind,native=job[:2]
        path={'movie':'movies','series':'series'}[kind]
        if type(native)!=int or native<=0:raise ValueError('invalid id')
        reply=await request('GET',f'/{path}/{native}/extended'+('?meta=episodes' if kind=='series' and native in (428752,253182) else ''))
        if reply is None:return
        if reply.status_code==404:
            send(dict(job=job,issue='not_found'))
            return
        try:body=reply.json()
        except ValueError:body=None
        if not isinstance(body,dict) or body.get('status')!='success' or not isinstance(body.get('data'),dict) or body['data'].get('id')!=native:
            send(dict(job=job,issue='invalid'))
            return
        send(dict(job=job,stamp=time.time_ns()//1000000,raw=body['data']))
    try:
        login=await request('POST','/login',json={'apikey':key})
        if login is None:return
        token=(login.json().get('data') or {}).get('token')
        if not token:raise RuntimeError('login failed')
        client.headers['Authorization']='Bearer '+token
        for offset in range(0,len(jobs),4):
            await asyncio.gather(*(one(job) for job in jobs[offset:offset+4]))
            if gate.halt:break
    finally:send({'stats':gate.report()})
async def main():
    data=json.load(sys.stdin)
    if not 1<=len(data['jobs'])<=128:raise ValueError('invalid bounds')
    async with httpx.AsyncClient(timeout=15,headers={'Accept':'application/json','User-Agent':'AnyList catalogue/1'}) as client:
        await run(client,os.environ['TVDB_API_KEY'],data['jobs'],data['slow'])
if __name__=='__main__':asyncio.run(main())
