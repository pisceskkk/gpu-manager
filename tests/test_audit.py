import unittest
from gpumanager.audit import parse_record

class AuditTests(unittest.TestCase):
    def test_kill(self):
        text='type=SYSCALL msg=audit(100.1:2): syscall=62 success=yes a0=4d2 a1=9 pid=200 uid=0 auid=1001 ses=3 tty=pts1 comm="kill" exe="/usr/bin/kill" key="gpu_manager_signals"'
        r=parse_record(text); self.assertEqual(r['target'],1234); self.assertEqual(r['signal'],9)
    def test_tgkill(self):
        text='type=SYSCALL msg=audit(100.1:2): syscall=234 success=yes a0=4d2 a1=4d3 a2=f pid=200 key="gpu_manager_signals"'
        r=parse_record(text); self.assertEqual(r['target'],1235); self.assertEqual(r['signal'],15)
    def test_failed_not_reported_as_success(self):
        self.assertIsNone(parse_record('type=SYSCALL syscall=62 success=no key="gpu_manager_signals"'))
