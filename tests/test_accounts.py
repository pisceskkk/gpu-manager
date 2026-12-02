import unittest,tempfile,pathlib,time
from gpumanager.storage import Store,SESSION_TTL
from gpumanager.ssh_accounts import validate_key


class AccountsTests(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory(); self.s=Store(pathlib.Path(self.tmp.name)/'db')
        self.password=self.s.bootstrap()
    def tearDown(self): self.s.db.close(); self.tmp.cleanup()
    def test_unique_initial_admin(self):
        self.assertIsNone(self.s.bootstrap())
        for change in ({'role':'user'},{'disabled':True},{'role':'initial_admin'}):
            with self.assertRaises(ValueError): self.s.update_user('q00946761',change,'q00946761')
    def test_session_expires_in_one_month(self):
        session=self.s.login('q00946761',self.password)
        self.assertTrue(self.s.auth(session))
        expires=self.s.db.execute("SELECT expires FROM tokens WHERE kind='session'").fetchone()[0]
        self.assertAlmostEqual(expires-time.time(),SESSION_TTL,delta=5)
    def test_disabled_revokes_sessions_and_keys(self):
        self.s.create_user('alice','')
        session=self.s.login('alice',''); key=self.s.token('alice','api','agent')
        self.assertTrue(self.s.auth(session)); self.assertTrue(self.s.auth(key))
        self.s.update_user('alice',{'disabled':True},'q00946761')
        self.assertIsNone(self.s.auth(session)); self.assertIsNone(self.s.auth(key))
    def test_password_change_revokes_old_tokens(self):
        session=self.s.login('q00946761',self.password)
        self.s.update_user('q00946761',{'password':'new'},'q00946761')
        self.assertIsNone(self.s.auth(session))
        self.assertTrue(self.s.auth(self.s.login('q00946761','new')))
    def test_no_admin_reset_initial_password(self):
        with self.assertRaises(ValueError): self.s.update_user('q00946761',{'password':'new'},'other_admin')
    def test_private_key_rejected(self):
        with self.assertRaises(ValueError): validate_key('-----BEGIN OPENSSH PRIVATE KEY-----')
    def test_options_in_public_key_rejected(self):
        with self.assertRaises(ValueError): validate_key('command="sh" ssh-ed25519 AAAA')


if __name__=='__main__': unittest.main()
