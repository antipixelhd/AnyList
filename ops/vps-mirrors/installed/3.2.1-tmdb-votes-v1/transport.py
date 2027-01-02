import asyncio,fcntl,json,sys,time,subprocess,os,sqlite3
from pathlib import Path
from datetime import datetime,timezone
from contextlib import closing,contextmanager
HERE=Path(__file__).resolve().parent.parent/'3.2.1-tmdb-live-v1'
sys.path.insert(0,str(HERE.parent/'3.2.1-tmdb-window-v1'))
from rolling import BASE,poll
APP='/srv/anylist-preview/beta'
STATE=HERE/'pause.json'
PATH=BASE/'typed-changes.sqlite3'
def save_pause(delay):
    now=time.time()
    tmp=STATE.with_suffix('.tmp')
    tmp.write_text(json.dumps(dict(until=now+max(60,delay or 0),slow=now+max(3600,(delay or 0)+1800))))
    os.replace(tmp,STATE)
def guard():
    status=json.loads(STATE.read_text()) if STATE.exists() else {}
    now=time.time()
    if now<status.get('until',0):raise RuntimeError('cooldown')
    return .1 if now<status.get('slow',0) else .034
class Transport:
    def __init__(self):
        self.starts=[]
        self.received=0
        self.proc=None
        self.interval=guard()
    def start(self):
        cmd=['sudo','-n','systemd-run','--collect','--wait','--quiet','--pipe','-p','User=anylist-beta',
             '-p','EnvironmentFile=/etc/anylist-preview/providers.env','-p','EnvironmentFile=/etc/anylist-preview/beta.env',
             '-p','WorkingDirectory='+APP+'/checkout/backend','-p','RuntimeMaxSec=480','-p','Nice=15',
             '-p','MemoryMax=350M','-p','NoNewPrivileges=yes','-p','ProtectSystem=strict',
             APP+'/.venv/bin/python','-B','-u','-c',Path(__file__).with_name('broker.py').read_text()]
        self.proc=subprocess.Popen(cmd,text=True,stdin=subprocess.PIPE,stdout=subprocess.PIPE,stderr=subprocess.DEVNULL)
    async def request(self,path,params):
        if not self.proc:self.start()
        if self.starts:await asyncio.sleep(max(0,self.interval+self.starts[-1]-time.monotonic()))
        self.starts.append(time.monotonic())
        self.proc.stdin.write(json.dumps([path,params])+'\n')
        self.proc.stdin.flush()
        line=self.proc.stdout.readline()
        if not line:raise RuntimeError('transport_stopped')
        self.received+=len(line)
        response=json.loads(line)
        if response.get('error'):
            code=response['error']
            if code=='rate_limited':save_pause(response['delay'])
            if code!='not_found':raise RuntimeError(code)
        return response
    async def fetch(self,path,params):
        result=await self.request(path,params)
        if 'data' not in result:raise RuntimeError('missing_page')
        return result['data']
    def close(self):
        if self.proc:
            self.proc.stdin.close()
            self.proc.wait(timeout=15)
            self.proc.stdout.close()
    def stats(self):
        return dict(calls=len(self.starts),bytes=self.received,
            min_gap_ms=round(min((b-a for a,b in zip(self.starts,self.starts[1:])),default=0)*1000,2),
            peak_1s=max((sum(t<=n<t+1 for n in self.starts) for t in self.starts),default=0))
@contextmanager
def dispatch():
    with (HERE/'dispatch.lock').open('a') as lock:
        fcntl.flock(lock,fcntl.LOCK_EX|fcntl.LOCK_NB)
        start=time.monotonic()
        with closing(Transport()) as transport:
            try:yield transport
            finally:print(json.dumps(dict(**transport.stats(),seconds=round(time.monotonic()-start,3))),flush=True)
