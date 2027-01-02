from admit import *
with closing(sqlite3.connect((HOME/'receipts.db').as_uri()+'?mode=ro',uri=True)) as c:
    c.execute("attach ? as baseline",(MIRROR.as_uri()+'?mode=ro',))
    print('unique pending',c.execute('select count(*) from (select distinct endpoint,native from unresolved)').fetchone())
    print('game flags by baseline/current',list(c.execute("""select u.reason,count(*),sum(b.id is not null),sum(o.revision=u.revision) from unresolved u join observation o using(endpoint,native) left join baseline.games b on b.id=u.native where u.endpoint='games' group by 1""")))
    print('unknown now',list(c.execute("""select o.scope,count(*),sum(o.blocked),sum(json_extract(o.data,'$.platforms') is null),sum(json_extract(o.data,'$.game_type') is null) from unresolved u join observation o using(endpoint,native) where u.endpoint='games' and u.reason='unknown_eligibility' group by 1""")))
    print('arrivals',c.execute('select count(*) from arrival').fetchone())
    for reason in ('verify_membership','ambiguous_order'):
        counts=Counter()
        for data,evidence in c.execute("""select o.data,u.evidence from unresolved u join observation o using(endpoint,native) where u.endpoint='games' and u.reason=?""",(reason,)):
            d=json.loads(data)
            for _,e in json.loads(evidence):
                counts.update(k for k,v in (e or {}).items() if k in d and ((isinstance(v,list) and set(d[k])-set(v)) or (reason=='ambiguous_order' and not isinstance(v,list) and d[k]!=v)))
        print(reason,counts)
