import tempfile,unittest
from unittest.mock import patch,AsyncMock
from contextlib import nullcontext
import refresh as r
from refresh import *
from screen import admit
class Worker(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        tmp=tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path=Path(tmp.name)/'source.db'
        self.db=sqlite3.connect(':memory:')
        self.addCleanup(self.db.close)
        install(self.db)
        setup(self.db)
        self.now=datetime.now(timezone.utc)
        self.raw=dict(id=8,title='Example',adult=False,genres=[],production_companies=[],
            keywords={'keywords':[]},release_dates={'results':[]},credits={'cast':[],'crew':[]},external_ids={'imdb_id':None})
        with closing(open_stage(self.path)) as src:
            stamp=datetime.fromtimestamp(self.now.timestamp()-86400*4,timezone.utc)
            ingest(src,[('movie',8,stamp.isoformat(),self.raw)],self.now)
            receipt=src.execute('select kind,native,observed,digest from detail').fetchone()
            settle(src,[receipt])
        self.db.execute('attach ? as src',(self.path.as_uri()+'?mode=ro',))
        with self.db:admit(self.db,'tmdb',(self.now.date().isoformat(),'movie',8,'changed'))
        self.item=plan(self.db,1)[1][0]
        self.http=AsyncMock()
        self.http.request.return_value=dict(data=self.raw,observed=self.now.isoformat())
    async def test_crash_replay_and_newer_signal(self):
        self.assertEqual(await stage(self.db,self.http,self.item),'staged')
        with self.assertRaises(RuntimeError):drain(self.db,1,lambda b:(_ for _ in ()).throw(RuntimeError()))
        with self.db:admit(self.db,'inventory',(self.now.date().isoformat(),'movie',8,'candidate_absence'))
        with patch.object(r,'STAGE',self.path),patch.object(r,'locked',nullcontext):
            result=drain(self.db,1,lambda b:['replay'])
        self.assertEqual(result['settled'],1)
        self.assertEqual(result['acknowledged'],0)
        self.assertEqual(self.db.execute('SELECT flags FROM work').fetchone(),(10,))
        self.assertEqual(self.db.execute('SELECT count(*) FROM delivery').fetchone(),(0,))
    async def test_partial_does_not_renew(self):
        self.raw.pop('keywords')
        self.assertEqual(await stage(self.db,self.http,self.item),'partial')
        self.assertEqual(self.db.execute('SELECT count(*) FROM work').fetchone(),(1,))
        self.assertEqual(plan(self.db,1)[1],[])
    async def test_reuse_and_age(self):
        self.db.execute('UPDATE work SET last=last-86400*8')
        self.db.commit()
        self.assertEqual(plan(self.db,1),(1,[]))
        with sqlite3.connect(self.path) as src:
            src.execute("UPDATE detail SET expires=unixepoch()+86400")
            src.execute('insert into verified_projection select kind,native,observed,digest from detail')
        self.db.execute('DELETE FROM outcome')
        self.db.commit()
        self.assertEqual(plan(self.db,1)[1][0][:3],('movie',8,0))
    async def test_thresholds_unknown_and_exclusions(self):
        raw=dict(adult=False,video=False,popularity=.99,vote_count=249)
        self.assertEqual(qualify(raw,'movie'),'outside')
        self.assertEqual(qualify(raw|dict(vote_count=250),'movie'),'qualified')
        self.assertEqual(qualify(raw|dict(popularity=1),'movie'),'qualified')
        self.assertEqual(qualify(raw|dict(vote_count=None),'movie'),'partial')
        self.assertEqual(qualify(raw|dict(video=True,popularity=5),'movie'),'excluded')
