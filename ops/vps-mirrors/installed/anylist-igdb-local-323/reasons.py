from admit import *
with closing(sqlite3.connect((HOME/'receipts.db').as_uri()+'?mode=ro',uri=True)) as c:
    stats=Counter()
    for g,data,blocked in c.execute("select native,data,blocked from unresolved join observation using(endpoint,native) where reason='new_game_hold'"):
        d=json.loads(data)
        state,item=candidate(c,g)
        if state=='missing_content_evidence':state+=' '+' '.join(k for k in ('name','slug','themes') if k not in d)
        if state=='pending':state+=' blocked' if blocked else ' incoming'
        if state in ('type_review','version_or_bundle'):state+=' '+igdb_game_class(d)
        stats[state]+=1
    print(stats)
