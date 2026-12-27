import unittest,tempfile
import test_games_pg as fixture
from test_game_imdb_fast_lanes import _make_mirror
from unittest.mock import patch,AsyncMock
from generation import *

class Changes(unittest.TestCase):
    def test_move_removal_and_unchanged(self):
        old={'imdb':{'tt1':['x'],'tt2':['y']},'wikidata':{'Q1':['a',['tt1']],'Q2':['b',['tt3']]}}
        new={'imdb':{'tt1':['x'],'tt4':['z']},'wikidata':{'Q1':['a',['tt5']]}}
        self.assertEqual(changes(old,old),set())
        self.assertEqual(changes(old,new),{'tt1','tt2','tt3','tt4','tt5'})
class Renewal(unittest.IsolatedAsyncioTestCase):
    cleanup=fixture.GamesDatabaseTests.cleanup
    async def asyncSetUp(self):
        await fixture.GamesDatabaseTests.asyncSetUp(self)
        self.temp=tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.path=Path(self.temp.name)/'state.gz'
        self.base_ids={'imdb':'old','wikidata':'wiki'}
        games=[dict(id=i,name=n,first_release_date=1609459200,game_type={'id':0},slug=f'game-{i}',platforms=[{'id':6,'name':'PC'}]) for i,n in enumerate(['Collision','Match','Pinned','Busy'],10)]
        tmp,mirror=_make_mirror(games)
        self.addCleanup(tmp.cleanup)
        self.mirror=mirror.path
        stamp=m.now()
        async with self.Session.begin() as db:
            for gen in ['old','new','wiki']:
                db.add(G(id=gen,source='imdb' if gen!='wiki' else 'wikidata',observed_at=stamp,active=gen!='old',
                    published_at=stamp,coverage={'scope':'games' if gen!='wiki' else 'complete_wikidata_game_links','complete':True}))
            await db.flush()
            db.add(R(generation='wiki',native='Q1',title='Unrelated',data={'fingerprint':'q','value':{'id':'Q1','claims':{}}}))
            for gen,names in [('old',['Collision']),('new',['Collision','Match','Collision','Pinned','Busy'])]:
                for i,name in enumerate(names,1):
                    db.add(R(generation=gen,native=f'tt{i}',title=name,year=2021,data={'fingerprint':name,'value':{'aliases':[]}}))
            for g in games:
                work=E(kind='game',name=g['name'],attributes={'game_class':'game','igdb_id':str(g['id'])})
                db.add(work)
                await db.flush()
                db.add(I(entity_id=work.id,namespace='igdb.game',external_id=str(g['id']),source='igdb'))
                if g['id']==12:db.add(I(entity_id=work.id,namespace='imdb.title',external_id='tt4',source='reviewed',evidence={'igdb_id':'12'}))
                if g['id']==13:db.add(S(provider='imdb',kind=m.JOB,entity_id=work.id,external_id=str(work.id),coverage={'state':'unresolved'},lease_token='active'))
    async def run_once(self):
        with patch('generation.impacted',return_value=set()):
            return await execute(self.Session,self.path,self.mirror,True,self.base_ids)
    async def test_changed_only_and_replay(self):
        result=await self.run_once()
        self.assertEqual(result['changed'],4)
        self.assertEqual(result['collisions'],1)
        self.assertEqual(result['bound_matched'],1)
        self.assertEqual(result['protected'],1)
        with patch.object(m.LocalIGDBMirror,'load',side_effect=AssertionError('idle scan')):
            self.assertEqual(await self.run_once(),{'idle':1})
        async with self.Session() as db:
            self.assertEqual(dict((await db.execute(select(I.external_id,I.source).where(I.namespace=='imdb.title'))).all()),{'tt2':'matched','tt4':'reviewed'})
    async def test_failure_does_not_checkpoint(self):
        with patch('generation.publish',AsyncMock(side_effect=RuntimeError('interrupted'))):
            with self.assertRaises(RuntimeError):await self.run_once()
        self.assertFalse(self.path.exists())
        self.assertEqual((await self.run_once())['bound_matched'],1)
    async def test_stale_stops_before_mapping(self):
        async with self.Session.begin() as db:
            g=await db.get(G,'new')
            g.observed_at=m.now()-timedelta(days=3)
        with self.assertRaises(RuntimeError):await self.run_once()
        self.assertFalse(self.path.exists())
    async def test_only_existing_jobs_can_receive_automatic_demand(self):
        from core.game_work import Priority,job_key
        from models.catalogue import MetadataSnapshot
        refs=m.LocalReferenceIndex()
        await refs.load(self.Session)
        mirror=m.LocalIGDBMirror(self.mirror)
        mirror.load()
        async with self.Session.begin() as db:
            wid=await db.scalar(select(I.entity_id).where(I.namespace=='igdb.game',I.external_id=='11'))
            db.add(MetadataSnapshot(provider='imdb',kind=m.JOB,entity_id=wid,external_id=str(wid),coverage={'state':'unresolved'}))
        stats=Counter()
        with patch('generation.impacted',return_value=set()):
            await publish(self.Session,refs,mirror,{'tt2':('corroborate',{'igdb_ids':[10,11]})},set(),stats)
        self.assertEqual(stats['automatic'],1)
        self.assertEqual(stats['corroboration_held'],1)
        async with self.Session() as db:
            demand=await db.scalar(select(m.GameWorkDemand).where(m.GameWorkDemand.key==job_key('imdb',m.JOB,wid)))
            self.assertEqual(demand.priority,int(Priority.AUTOMATIC))
