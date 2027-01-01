from pathlib import Path
import sys,time,subprocess,fcntl,json,sqlite3,os
from contextlib import closing
ROOT=Path(__file__).resolve().parent
sys.path.insert(0,str(ROOT.parent/'3.2.1-tvdb-refresh-v2'))
from worker import cmd,WORK
def main(mode):
    with (ROOT/'credits.lock').open('a') as lock:
        fcntl.flock(lock,fcntl.LOCK_EX|fcntl.LOCK_NB)
        path=ROOT/'cursor.json'
        old=json.loads(path.read_text()) if path.exists() else {}
        with closing(sqlite3.connect(WORK.as_uri()+'?mode=ro',uri=True)) as db:
            mark=list(db.execute("select (select max(rowid) from outcome),(select max(rowid) from tvdb_result)").fetchone())
        cursor=old.get('cursor',['','']) if mode=='timer' else ['','']
        if mode=='timer' and not cursor[0] and mark==old.get('mark') and time.time()-old.get('last',0)<3600:
            print('unchanged journals')
            return
        command=cmd('publish.py')
        command[command.index('RuntimeMaxSec=260')]='RuntimeMaxSec=55'
        command[-1]=(ROOT/'credits.py').read_text()
        i=command.index('--pipe')+1
        command[i:i]=['-p','IPAddressDeny=any','-p','IPAddressAllow=localhost']
        data=json.dumps(dict(cursor=cursor,apply=mode=='timer'))
        result=json.loads(subprocess.run(command,input=data,text=True,stdout=subprocess.PIPE,check=True).stdout)
        print(json.dumps(dict(**result['stats'],seconds=result.get('seconds'),more=bool(result['cursor'][0]))))
        if mode=='timer' and 'disabled' not in result['stats']:
            temp=path.with_suffix('.next')
            start_mark=old.get('mark',mark) if cursor[0] else mark
            temp.write_text(json.dumps(dict(cursor=result['cursor'],mark=start_mark,last=time.time())))
            os.replace(temp,path)
if __name__=='__main__':main(sys.argv[1])
