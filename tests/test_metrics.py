import sqlite3,tempfile,time,unittest
from pathlib import Path
from gpumanager.storage import Store


class MetricsTests(unittest.TestCase):
    def setUp(self):
        self.temp=tempfile.TemporaryDirectory(); self.path=Path(self.temp.name)/'db'
        self.store=Store(self.path); self.now=int(time.time()//86400)*86400+40000

    def tearDown(self):
        self.store.db.close(); self.temp.cleanup()

    def test_weighted_averages_all_grains(self):
        for at,value in [(self.now,10),(self.now+5,30),(self.now+65,80)]:
            self.store.metric(at,value,20,40)
        for grain,count in [('minute',2),('hour',1),('day',1)]:
            rows=self.store.history(grain,self.now-1,self.now+100,self.now+100)['points']
            self.assertEqual(len(rows),count)
            self.assertEqual(sum(r['samples'] for r in rows),3)
            self.assertAlmostEqual(sum(r['util']*r['samples'] for r in rows)/3,40)

    def test_retention_preserves_daily_data(self):
        for age in (100*86400,8*86400,2*86400,0):self.store.metric(self.now-age,40,50,20)
        for grain,count in [('minute',1),('hour',2),('day',4)]:
            rows=self.store.history(grain,self.now-101*86400,self.now+1,self.now)['points']
            self.assertEqual(len(rows),count)
        days=self.store.history('day',self.now-101*86400,self.now+1,self.now)['points']
        self.assertTrue(all((r['bucket']+28800)%86400==0 for r in days))

    def test_legacy_migration_is_idempotent(self):
        bucket=int(self.now//3600)*3600
        self.store.db.execute('INSERT INTO metrics VALUES(?,2,60,100,80)',(bucket,));self.store.db.commit()
        self.store.db.close();self.store=Store(self.path)
        self.store.db.close();self.store=Store(self.path)
        for grain in ('hour','day'):
            rows=self.store.history(grain,bucket,bucket+3600,self.now+3600)['points']
            self.assertEqual(rows[0]['samples'],2);self.assertEqual(rows[0]['util'],30)
        self.assertEqual(self.store.history('minute',bucket,bucket+3600,self.now+3600)['points'],[])

    def test_invalid_queries(self):
        for grain,start,end in [('invalid',1,2),('hour',2,1),('minute',float('nan'),3)]:
            with self.assertRaises(ValueError):self.store.history(grain,start,end,self.now)
