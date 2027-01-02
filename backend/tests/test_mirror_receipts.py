"""Queue monitoring must distinguish downtime, idle acquisition and a rollback."""
from contextlib import closing
from pathlib import Path
import runpy
import sqlite3
import unittest

sample = runpy.run_path(str(Path(__file__).resolve().parents[2] /
                            "ops/vps-mirrors/delivery/receipts.py"))["sample"]


class ReceiptTests(unittest.TestCase):
    def test_idle_rollback_and_stalled_acknowledgements(self):
        def read(revision, previous, now, ack=20, backlog=True, arrival=None):
            with closing(sqlite3.connect(":memory:")) as db:
                db.executescript("""
                    CREATE TABLE clock(seq,revision);
                    CREATE TABLE arrival(revision);
                    CREATE TABLE work(first_at);
                    CREATE TABLE source_change(first_at);
                    CREATE TABLE impact(game,epoch);
                    CREATE TABLE impact_receipt(game,epoch,checked);
                    CREATE TABLE impact_hold(game);
                    INSERT INTO work VALUES(9000000);
                    INSERT INTO impact VALUES(1,2);
                """)
                db.execute("INSERT INTO clock VALUES(1,?)", (revision,))
                db.execute("INSERT INTO arrival VALUES(?)", (revision if arrival is None else arrival,))
                db.execute("INSERT INTO impact_receipt VALUES(1,?,?)", (1 if backlog else 2, ack))
                db.commit()
                return sample(db, previous, now)
        first = read(50, {}, 10000)
        self.assertEqual((first["work_age"], first["impact_stalled"]), (1000, 0))
        second = read(50, first, 12000)
        self.assertEqual((second["quiet_seconds"], second["impact_stalled"]), (2000, 2000))
        recovered = read(52, second, 12500, arrival=50)
        self.assertEqual(recovered["quiet_seconds"], 2500)
        third = read(51, second, 13000, 12980)
        self.assertEqual((third["quiet_seconds"], third["impact_stalled"]), (0, 20))
        restored = read(4, third, 14000, backlog=False)
        self.assertTrue(restored["restored"])
        self.assertEqual((restored["revision"], restored["impact_stalled"]), (51, 0))
