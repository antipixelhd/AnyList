import sqlite3,tempfile,unittest
from datetime import datetime,timezone
from pathlib import Path
from test_stage_tvmaze import ep,source
from poll import poll,stage,capture,drain,FEED,DAY,CACHE_DELAY

class Pilot(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        tmp=tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root=Path(tmp.name)
        self.ids=list(range(1,7))
        self.now=2000000000
        self.rows={i:[ep(i,i)] for i in self.ids}
        self.feed={'20':self.now-4000}
        self.fail=None
        initial=source(datetime.fromtimestamp(self.now,timezone.utc).isoformat(),self.rows)
        capture(self.root/'capture.sqlite3',self.feed,self.ids,self.now,source_now=self.now)
        stage(self.root/'source.sqlite3',initial,self.ids)
        drain(self.root/'source.sqlite3')
    async def get(self,path):
        if path==FEED:return self.feed
        show=int(path.split('/')[2])
        if self.fail==show:raise IOError('interrupted')
        return self.rows[show]
    async def advance(self,seconds=900):
        self.now+=seconds
        return await poll(self.root,self.ids,self.get,lambda:self.now)
    def read(self,query,base='source'):
        with sqlite3.connect(self.root/(base+'.sqlite3')) as db:
            return db.execute(query).fetchall()
    async def test_gap_failure_restart_and_overlap(self):
        self.fail=4
        before=self.read('SELECT * FROM capture','capture')
        with self.assertRaises(IOError):await self.advance(2*DAY)
        self.assertEqual(self.read('SELECT * FROM capture','capture'),before)
        self.fail=None
        result=await self.advance()
        self.assertTrue(result['gap'])
        self.assertEqual((result['requests'],result['applied']),(7,0))
        self.assertEqual((await self.advance())['requests'],1)
        self.assertEqual((await self.advance(DAY))['shows'],6)
    async def test_new_and_renumbered_delayed_and_failed_show(self):
        await self.advance()
        self.feed={'2':self.now-100}
        self.assertEqual((await self.advance())['shows'],0)
        self.fail=2
        with self.assertRaises(IOError):await self.advance(CACHE_DELAY)
        self.assertEqual(self.read('SELECT show_id FROM pending_show','capture'),[(2,)])
        self.fail=None
        self.feed={'45':self.now-4000}
        self.rows[2]=[ep(2,2,2),ep(99,2,1)]
        out=await self.advance()
        self.assertEqual((out['shows'],out['applied'],out['pending']),(1,2,0))
        self.assertEqual(self.read('SELECT count(*) FROM episode WHERE first_absent_at IS NOT NULL'),[(0,)])
        self.feed={'2':self.now-4000}
        self.assertEqual((await self.advance())['requests'],1)
    async def test_destination_only_move_and_independent_removal(self):
        self.rows[1].append(ep(99,1,2))
        await self.advance()
        self.rows[1].pop()
        self.rows[3].append(ep(99,3,2))
        self.feed={'3':self.now-3300}
        out=await self.advance()
        self.assertEqual((out['shows'],out['applied']),(2,1))
        self.assertEqual(self.read('SELECT show_id FROM published_episode WHERE native=99'),[(3,)])
        self.rows[3].pop()
        self.feed={'3':self.now-3300}
        self.assertEqual((await self.advance())['changes'],{'suspected_absence':1})
        self.assertEqual((await self.advance(CACHE_DELAY))['shows'],0)
        self.assertEqual(self.read('SELECT count(*) FROM published_episode'),[(7,)])
        out=await self.advance()
        self.assertEqual((out['shows'],out['changes']),(6,{'withdraw':1}))
        self.assertEqual(self.read('SELECT count(*) FROM published_episode'),[(6,)])
    async def test_missed_edit_found_by_periodic_reconciliation_with_healthy_feed(self):
        await self.advance()
        for _ in range(3):self.assertEqual((await self.advance(21600))['shows'],0)
        self.rows[4]=[ep(4,4,1,60)]
        out=await self.advance(21600)
        self.assertEqual((out['gap'],out['shows'],out['applied']),(False,6,1))
