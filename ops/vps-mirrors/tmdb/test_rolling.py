import tempfile,unittest,sqlite3
from pathlib import Path
from rolling import *
sys.path.insert(0,str(HERE.parent/'3.2.1-screen-v1'))
import screen

def page(n,ids,total=2,pages=2):
    return dict(page=n,total_pages=pages,total_results=total,results=[dict(id=i) for i in ids])
class Cases(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        tmp=tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path=Path(tmp.name)/'typed-changes.sqlite3'
        self.today=FIRST+timedelta(days=1)
        self.calls=[]
    async def get(self,endpoint,args):
        self.calls.append((endpoint,args['start_date'],args['page']))
        return page(args['page'],[args['page']])
    def read(self,query):
        with sqlite3.connect(self.path) as db:return db.execute(query).fetchall()
    async def test_crash_and_new_day_overlap_through_intake(self):
        await poll(self.path,self.today,self.get,1)
        async def fail(*args):raise TimeoutError
        with self.assertRaises(TimeoutError):await poll(self.path,self.today,fail)
        result=await poll(self.path,self.today,self.get)
        self.assertEqual((result['pages'],result['states']),(3,{'verified':2}))
        self.assertEqual((await poll(self.path,self.today,self.get))['pages'],0)
        self.assertEqual((await poll(self.path,self.today+timedelta(days=1),self.get))['pages'],8)
        with sqlite3.connect(':memory:') as dest,sqlite3.connect(self.path) as src:
            screen.install(dest)
            for n in (8,0):
                self.assertEqual(screen.pull(dest,src,'tmdb','pending',"day,kind,id,'changed'"),n)
            self.assertEqual(dest.execute('SELECT count(*) FROM work').fetchone()[0],4)
    async def test_duplicate_and_changed_extent_retained_until_stable(self):
        async def drift(endpoint,args):
            n=args['page']
            return page(n,[93],pages=3 if n==1 and endpoint=='/movie/changes' else 2)
        self.assertEqual((await poll(self.path,self.today,drift))['states'],{'retry':2})
        self.assertEqual((await poll(self.path,self.today,self.get))['pages'],0)
        self.assertEqual((await poll(self.path,self.today+timedelta(days=1),self.get))['states'],{'verified':4})
        self.assertEqual(self.read('select count(*) from pending where id=93'),[(2,)])
    async def test_malformed_and_transaction_failure(self):
        async def bad(*args):return page(2,[1])
        with self.assertRaises(ValueError):await poll(self.path,self.today,bad)
        with sqlite3.connect(self.path) as db:
            db.execute("CREATE TRIGGER reject BEFORE UPDATE ON sweep BEGIN SELECT RAISE(ABORT,'stop'); END")
        with self.assertRaises(sqlite3.IntegrityError):await poll(self.path,self.today,self.get)
        self.assertEqual(self.read('SELECT count(*) FROM pending'),[(0,)])
        self.assertEqual(self.read('SELECT count(*) FROM sample'),[(0,)])
        self.assertEqual(self.read('SELECT DISTINCT next_page FROM sweep'),[(1,)])
    async def test_window_gap_and_bounded_dispatch(self):
        out=await poll(self.path,FIRST+timedelta(days=17),self.get)
        self.assertEqual((out['pages'],out['missed']),(24,1))
        self.assertEqual(self.read('SELECT * FROM missed'),[('2026-12-10','2026-12-13')])
        self.assertEqual(self.calls[0][1],'2026-12-14')


class PageLimitCases(unittest.TestCase):
    def test_current_large_completed_day_is_accepted(self):
        from capture_changes import journal, record
        with tempfile.TemporaryDirectory() as tmp:
            with journal(Path(tmp) / 'changes.sqlite3') as db:
                record(db, '2026-12-20', 'movie', 1, page(1, [1], total=170325, pages=1704))

    def test_unbounded_page_count_is_rejected(self):
        from capture_changes import journal, record
        with tempfile.TemporaryDirectory() as tmp:
            with journal(Path(tmp) / 'changes.sqlite3') as db:
                with self.assertRaises(ValueError):
                    record(db, '2026-12-20', 'movie', 1, page(1, [1], total=600000, pages=5001))


