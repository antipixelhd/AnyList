from contextlib import closing
import unittest

from capture import open_cursors, rotate_feed, save, select_lane, setup, UPDATE_KINDS


class TVDBTest(unittest.TestCase):
    def setUp(self):
        self.db = self.enterContext(closing(setup(':memory:')))
        open_cursors(self.db, 100)

    def test_typed_overlap_and_merge(self):
        row = dict(recordId=3,timeStamp=100,methodInt=3,mergeToType='series',mergeToId=9)
        save(self.db,'update:series',100,0,dict(status='success',data=[row,row],links={'next':'/v4/updates?page=1'}))
        save(self.db,'update:series',100,1,dict(status='success',data=[row],links={'next':None}))
        save(self.db,'movies',100,0,dict(status='success',data=[dict(id=3)],links={'next':None}))
        save(self.db,'series',100,0,dict(status='success',data=[dict(id=3)],links={'next':None}))
        self.assertEqual(self.db.execute('SELECT kind,id,merge_id FROM events').fetchall(),[('series',3,9)])
        self.assertEqual(self.db.execute('SELECT count(*) FROM ids').fetchone(),(2,))

    def test_invalid_page_preserves_checkpoint(self):
        for links, rows in [({'next':'https://example.org/v4/movies?page=1'},[dict(id=1)]),
                            ({'next':None},[dict(id=1),dict(id=-1)])]:
            with self.assertRaises(ValueError):
                save(self.db,'movies',100,0,dict(status='success',data=rows,links=links))
            self.assertEqual(self.db.execute("SELECT page FROM cursor WHERE lane='movies'").fetchone(),(0,))
            self.assertEqual(self.db.execute('SELECT count(*) FROM ids').fetchone(),(0,))

    def test_feed_overlap_waits_for_every_lane_and_preserves_inventory(self):
        rotate_feed(self.db, 400)
        for lane in (kind for kind in UPDATE_KINDS if kind != 'episodes'):
            save(self.db,'update:' + lane,100,0,dict(status='success',data=[],links={'next':None}))
        rotate_feed(self.db, 1200)
        self.assertEqual(self.db.execute('SELECT committed_through FROM feed').fetchone(),(0,))
        save(self.db,'update:episodes',100,0,dict(status='success',data=[],links={'next':None}))
        save(self.db,'movies',100,0,dict(status='success',data=[dict(id=3)],links={'next':None}))
        rotate_feed(self.db, 1200)
        self.assertEqual(self.db.execute('SELECT committed_through,window_through FROM feed').fetchone(),(340,1140))
        self.assertEqual(self.db.execute("SELECT page,done FROM cursor WHERE lane='movies'").fetchone(),(1,1))
        self.assertEqual(self.db.execute("SELECT page,done FROM cursor WHERE lane='update:movies'").fetchone(),(0,0))

    def test_repairs_old_id_only_pages_with_original_namespace(self):
        for kind in UPDATE_KINDS:
            save(self.db,'update:' + kind,100,0,dict(status='success',data=[],links={'next':None}))
        for kind in ('movies','series'):
            save(self.db,kind,100,0,dict(status='success',data=[],links={'next':None}))
        with self.db:
            self.db.execute("INSERT INTO ids VALUES('movies',3)")
        self.assertEqual(select_lane(self.db),('repair:movies',100,0))
        data = [dict(id=3,name='Synthetic',private='discarded')]
        save(self.db,'repair:movies',100,0,dict(status='success',data=data,links={'next':'/v4/movies?page=1'}))
        self.assertIsNone(select_lane(self.db))
        self.assertEqual(self.db.execute("SELECT kind,id,facts FROM title_facts").fetchone(),
                         ('movies',3,'{"id":3,"name":"Synthetic"}'))
