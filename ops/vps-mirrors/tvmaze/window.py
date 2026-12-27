"""One coordinated beta pilot run. No recurring privilege or credentials."""
import contextlib,subprocess,hashlib,time,sys,select,json
from pathlib import Path
APP='/srv/anylist-preview/beta'
INSTALL='/opt/anylist-mirror-tvmaze-v1'
DATA='/var/lib/anylist-mirror-tvmaze-v1'
def key(label):
    return int.from_bytes(hashlib.sha256(label.encode()).digest()[:8],'big',signed=True)
def query(proc,sql):
    proc.stdin.write(sql+';\n')
    proc.stdin.flush()
    if not select.select([proc.stdout],[],[],5)[0] or proc.stdout.readline().strip()!='t':
        raise RuntimeError('TVmaze admission unavailable')
@contextlib.contextmanager
def reserve(cmd,locks):
    with subprocess.Popen(cmd,stdin=subprocess.PIPE,stdout=subprocess.PIPE,text=True) as proc:
        try:
            proc.stdin.write("BEGIN READ ONLY; SET LOCAL idle_in_transaction_session_timeout='35s'; SET LOCAL statement_timeout='2s';\n")
            for label in locks:
                query(proc,f'SELECT pg_try_advisory_xact_lock({key(label)})')
            query(proc,"SELECT NOT EXISTS (SELECT 1 FROM catalogue_provider_budgets WHERE provider='tvmaze' AND next_request_at>now() AT TIME ZONE 'utc')")
            yield proc
        finally:
            proc.stdin.close() # rollback and release the advisory locks on EOF
def run(probe):
    with contextlib.ExitStack() as stack:
        procs=[]
        rate='catalogue-provider:tvmaze'
        slot='catalogue-tvmaze-slot:0'
        opts=['-XqAt','-v','ON_ERROR_STOP=1']
        for n in (1,2):
            cmd=['sudo','-n','-u','postgres','psql','-d','anylist_preview_development_'+str(n),*opts]
            procs.append(stack.enter_context(reserve(cmd,[slot,rate])))
        cmd=['sudo','-n','docker','exec','-i','anylist-database-1','sh','-c',
             'exec psql -U "$POSTGRES_USER" -d "$POSTGRES_DB" -XqAt -v ON_ERROR_STOP=1']
        procs.append(stack.enter_context(reserve(cmd,[slot,rate])))
        def verify():
            for proc in procs:query(proc,'SELECT true')
        verify()
        if probe:
            print('Three read-only reservations verified, no HTTP')
            return
        time.sleep(1.05)
        cmd=['sudo','-n','systemd-run','--collect','--wait','--quiet','--pipe',
            '-p','User=anylist-beta','-p','WorkingDirectory='+APP+'/checkout/backend',
            '-p','EnvironmentFile=/etc/anylist-preview/beta.env','-p','UMask=0077',
            '-p','RuntimeMaxSec=45','-p','NoNewPrivileges=yes','-p','ProtectSystem=strict',
            '-p','ReadWritePaths='+DATA,'-p','PrivateTmp=yes','-p','Nice=15',
            APP+'/.venv/bin/python','-B','-u',INSTALL+'/live.py']
        try:
            with subprocess.Popen(cmd,stdin=subprocess.PIPE,stdout=subprocess.PIPE,text=True) as proc:
                count=0
                result=None
                for line in proc.stdout:
                    if line.strip()=='admit':
                        count+=1
                        if count>7:raise ValueError('Pilot bound')
                        verify()
                        proc.stdin.write('ok\n')
                        proc.stdin.flush()
                    elif line.startswith('result '):
                        result=json.loads(line[7:])
                if proc.wait() or not result or count!=result['requests']:
                    raise RuntimeError('Pilot stopped')
                print(json.dumps(result))
        finally:
            time.sleep(1.05)
if __name__=='__main__':
    if sys.argv[1:]==['--scheduled']:
        from guard import verify
        verify()
        run(False)
    else:
        run(sys.argv[1:]!=['--once'])
