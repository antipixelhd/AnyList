"""Re-admit only v1 rejected release records with zero precision code, without crossing newer receipts."""
from local import *
with (HOME/'local.lock').open('a') as lock,closing(sqlite3.connect((HOME/'receipts.db').as_uri()+'?mode=rw',uri=True)) as db:
    import fcntl
    fcntl.flock(lock,fcntl.LOCK_EX|fcntl.LOCK_NB)
    setup(db,MIRROR,INDEX)
    count=0
    with db:
        db.execute('BEGIN IMMEDIATE')
        rows=db.execute("""SELECT u.endpoint,u.native,u.revision,u.evidence FROM unresolved u
            JOIN observation o USING(endpoint,native,revision)
            WHERE u.reason='incomplete_fields' AND u.endpoint='release_dates' AND o.data='{}'
            AND NOT EXISTS (SELECT 1 FROM source_change s WHERE s.endpoint=u.endpoint AND s.native=u.native)
            AND NOT EXISTS (SELECT 1 FROM work w WHERE w.endpoint=u.endpoint AND w.native=u.native)""").fetchall()
        for ep,n,r,data in rows:
            events=json.loads(data)
            if len(events)!=1 or events[0][1].get('date_format')!=0:continue
            action,row=events[0]
            key=(ep,n,r)
            db.execute("INSERT INTO source_change VALUES(?,?,?,0,0,?,1,?)",(*key,action,dump(row)))
            db.execute("DELETE FROM unresolved WHERE endpoint=? AND native=? AND revision=? AND reason='incomplete_fields'",key)
            db.execute("DELETE FROM observation WHERE endpoint=? AND native=? AND revision=? AND data='{}'",key)
            count+=1
    print('requeued',count)
