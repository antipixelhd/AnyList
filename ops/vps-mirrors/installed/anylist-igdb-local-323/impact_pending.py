import sqlite3
import sys
from contextlib import closing

with closing(sqlite3.connect('file:/var/lib/anylist-igdb-inbox/receipts.db?mode=ro', uri=True)) as db:
    if not db.execute("select 1 from sqlite_master where name='impact'").fetchone():
        sys.exit(1)
    if db.execute(
        """select 1 from impact i
           left join impact_receipt r on r.game=i.game
           where (r.epoch is null or r.epoch<i.epoch)
             and not exists (select 1 from work w where w.endpoint='games' and w.native=i.game)
             and not exists (select 1 from source_change sc where sc.endpoint='games' and sc.native=i.game)
           limit 1"""
    ).fetchone():
        sys.exit(0)
sys.exit(1)
