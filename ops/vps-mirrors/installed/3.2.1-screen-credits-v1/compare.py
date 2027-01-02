import json,statistics
before,after=(json.load(open(k+'.json'))['samples'] for k in ['before','after'])
keys='case mode state rows result_identity total has_more pending payload_bytes provider_requests provider_payload_bytes db_reads db_writes'.split()
print('pairs',len(before),len(after))
for k in keys:
 print(k,sum(a.get(k)!=b.get(k) for a,b in zip(before,after,strict=True)))
for state in sorted(set(r['state'] for r in before)):
 for run in (before,after):
    rows=[r for r in run if r['state']==state]
    print(state,len(rows),round(statistics.median(r['ms'] for r in rows),2),*[sum(r.get(k,0) for r in rows) for k in ('db_reads','db_writes','provider_requests','payload_bytes')])
