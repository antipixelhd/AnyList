import sqlite3,sys
from contextlib import closing
with closing(sqlite3.connect('file:/var/lib/anylist-igdb-inbox/receipts.db?mode=ro',uri=True)) as db:
    if db.execute('select 1 from source_change limit 1').fetchone():
        sys.exit(0)
    if db.execute("select 1 from sqlite_master where name='fan'").fetchone() and db.execute('select 1 from fan limit 1').fetchone():
        sys.exit(0)
sys.exit(1)
