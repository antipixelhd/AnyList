from datetime import datetime,timezone
def reopen(db,today,now):
    db.execute('''CREATE TABLE IF NOT EXISTS retries(day TEXT,kind TEXT,round TEXT,
              attempts INTEGER,last INTEGER,PRIMARY KEY(day,kind,round))''')
    with db:
        db.execute('BEGIN IMMEDIATE')
        rows=db.execute("""SELECT day,kind,round FROM sweep WHERE phase='retry' AND round=?
                         AND day>=date(?,'-13 days')""",(today,today)).fetchall()
        accepted=0
        for key in rows:
            old=db.execute('SELECT attempts,last FROM retries WHERE day=? AND kind=? AND round=?',key).fetchone()
            if old and (old[0]>=2 or now-old[1]<3600):continue
            db.execute('INSERT OR REPLACE INTO retries VALUES(?,?,?,?,?)',(*key,1 if not old else old[0]+1,now))
            db.execute("UPDATE sweep SET next_page=1,pages=NULL,total=NULL,unstable=0,phase='running' WHERE day=? AND kind=? AND round=?",key)
            db.execute('DELETE FROM sample WHERE day=? AND kind=?',key[:2])
            accepted+=1
        return accepted
