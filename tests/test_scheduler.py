import unittest
from gpumanager.scheduler import Scheduler,Conflict,directory_owner

NOW=1800000000 # UTC half-hour aligned


class SchedulerTests(unittest.TestCase):
    def test_legacy_root_external_does_not_block_jobs(self):
        s=Scheduler(); a=s.agent('a',1,600,'test',NOW); s.tick(NOW,[])
        root=s.new('root','human','external',NOW+5)
        root.update(id='root-external',cards=list(range(8)),start=NOW+5,end=NOW+305,
                    exclusive=True,external=True,status='active',ever_used=True)
        s.leases.insert(0,root)
        process={'pid':123,'gpu':0,'cwd':'/home/a/task'}
        self.assertEqual(s.tick(NOW+5,[process]),[])
        b=s.agent('b',1,60,'test',NOW+5)
        self.assertEqual(b['start'],NOW+5)

    def test_contiguous_and_pack_concurrent_agents(self):
        s=Scheduler(); a=s.agent('a',4,3600,'test',NOW); b=s.agent('b',4,3600,'test',NOW)
        self.assertEqual(a['cards'],[0,1,2,3]); self.assertEqual(b['cards'],[4,5,6,7])
        self.assertEqual(a['start'],b['start'])

    def test_small_backfill_does_not_delay_big_head(self):
        s=Scheduler(); a=s.agent('a',4,3600,'a',NOW); s.tick(NOW,[])
        b=s.agent('b',8,1800,'b',NOW+1); c=s.agent('c',4,600,'c',NOW+2)
        self.assertEqual(b['start'],NOW+3600)
        self.assertEqual(c['start'],NOW+2)
        self.assertEqual(c['cards'],[4,5,6,7])
        self.assertEqual(b['start'],NOW+3600)

    def test_human_preempts_after_fifteen_minutes(self):
        s=Scheduler(); a=s.agent('a',8,7200,'a',NOW); s.tick(NOW,[])
        h=s.human('h',8,NOW+10,NOW+3610,True,'',NOW+10)
        self.assertEqual(h['start'],NOW+910)
        self.assertEqual(a['revoke_at'],NOW+910)
        s.tick(NOW+909,[]); self.assertEqual(a['status'],'active')
        s.tick(NOW+910,[]); self.assertEqual(a['status'],'preempted')

    def test_human_uses_idle_cards_immediately(self):
        s=Scheduler(); s.agent('a',4,7200,'a',NOW); s.tick(NOW,[])
        h=s.human('h',4,NOW,NOW+3600,True,'',NOW)
        self.assertEqual(h['start'],NOW); self.assertEqual(h['cards'],[4,5,6,7])

    def test_cannot_cover_other_human_exclusive(self):
        s=Scheduler(); s.human('a',8,NOW,NOW+3600,True,'',NOW)
        with self.assertRaises(Conflict): s.human('b',1,NOW,NOW+1800,False,'',NOW)

    def test_agent_must_have_purpose(self):
        with self.assertRaises(Conflict): Scheduler().agent('a',1,60,' ',NOW)

    def test_limits(self):
        for start,duration in [(NOW,86401),(NOW+8*86400,1800),(NOW,1700),(NOW+61,1800)]:
            with self.assertRaises(Conflict): Scheduler().human('a',1,start,start+duration,False,'',NOW)

    def test_idle_exclusive_opens_after_half(self):
        s=Scheduler(); h=s.human('h',8,NOW,NOW+14400,True,'',NOW)
        s.tick(NOW+7199,[]); self.assertTrue(h['exclusive'])
        s.tick(NOW+7200,[]); self.assertFalse(h['exclusive']); self.assertTrue(h['relaxed'])

    def test_used_human_keeps_exclusive(self):
        s=Scheduler(); h=s.human('h',8,NOW,NOW+14400,True,'',NOW)
        s.tick(NOW+10,[{'pid':1,'gpu':0,'cwd':'/home/h/task'}]); s.tick(NOW+7200,[])
        self.assertTrue(h['exclusive'])

    def test_shared_agent_and_reclaim(self):
        s=Scheduler(); h=s.human('h',8,NOW,NOW+7200,False,'',NOW)
        a=s.agent('a',4,3600,'test',NOW+1); s.tick(NOW+1,[])
        s.control(h['id'],'exclusive',NOW+2)
        self.assertEqual(a['status'],'preempted'); self.assertTrue(h['exclusive'])
        s.tick(NOW+3,[]); self.assertTrue(h['exclusive'])

    def test_other_human_prevents_reclaim(self):
        s=Scheduler(); h=s.human('h',8,NOW,NOW+7200,False,'',NOW)
        s.human('other',1,NOW,NOW+1800,False,'',NOW)
        with self.assertRaises(Conflict): s.control(h['id'],'exclusive',NOW+1)

    def test_finish_last_agent_process_releases(self):
        s=Scheduler(); a=s.agent('a',1,3600,'test',NOW,grace=3600)
        p={'pid':123,'gpu':0,'cwd':'/home/a/task'}
        s.tick(NOW,[p]); s.tick(NOW+5,[]); self.assertEqual(a['status'],'active')
        s.tick(NOW+10,[]); self.assertEqual(a['status'],'active')
        s.tick(NOW+3600,[]); self.assertEqual(a['status'],'completed')
        self.assertEqual(s.tick(NOW+3605,[p]),[p])

    def test_workdir_is_required(self):
        s=Scheduler(); s.agent('alice',1,3600,'test',NOW)
        invalid=[{'pid':i,'gpu':0,'cwd':p} for i,p in enumerate(['/root','/home','/home/root','/home/root/task','/home/alice-other/task'])]
        self.assertEqual(s.tick(NOW,invalid),invalid)
        valid=[{'pid':10,'gpu':0,'cwd':'/home/alice'},
               {'pid':11,'gpu':0,'cwd':'/home/alice/'},
               {'pid':12,'gpu':0,'cwd':'/home/alice/task'}]
        self.assertEqual(s.tick(NOW+5,valid),[])

    def test_wrong_card_unprotected(self):
        s=Scheduler(); s.agent('alice',1,3600,'test',NOW)
        p={'pid':1,'gpu':1,'cwd':'/home/alice/task'}
        self.assertEqual(s.tick(NOW,[p]),[p])

    def test_block_drains_existing_borrower(self):
        s=Scheduler(); h=s.human('h',8,NOW,NOW+7200,False,'',NOW)
        a=s.agent('a',1,3600,'test',NOW)
        p={'pid':1,'gpu':0,'cwd':'/home/a/task'}
        s.tick(NOW,[p]); s.control(h['id'],'block',NOW+1)
        new={'pid':2,'gpu':0,'cwd':'/home/a/task'}
        self.assertEqual(s.tick(NOW+5,[p,new]),[new])

    def test_cancel_releases_future_agent_plan(self):
        s=Scheduler(); h=s.human('h',8,NOW,NOW+3600,True,'',NOW)
        a=s.agent('a',8,1800,'test',NOW)
        self.assertEqual(a['start'],NOW+3600)
        s.control(h['id'],'cancel',NOW+5); self.assertEqual(a['start'],NOW+5)


if __name__=='__main__': unittest.main()
