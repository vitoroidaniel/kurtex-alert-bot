import tempfile
import unittest
from unittest.mock import patch
from backend.storage import web_security as w

class WebSecurityTests(unittest.TestCase):
    def test_sessions_and_revocation(self):
        with tempfile.TemporaryDirectory() as tmp:
            w.initialize(tmp)
            a=w.issue(tmp,42,"desktop")
            b=w.issue(tmp,42,"mobile")
            c=w.issue(tmp,43,"desktop")
            self.assertTrue(w.valid(tmp,42,a))
            self.assertFalse(w.valid(tmp,43,a))
            self.assertFalse(w.revoke(tmp,42,w.digest(c)))
            self.assertEqual(len(w.list_sessions(tmp,42,a)),2)
            self.assertTrue(w.revoke(tmp,42,w.digest(b)))
            self.assertFalse(w.valid(tmp,42,b))
            self.assertTrue(w.valid(tmp,42,a))
            self.assertTrue(w.valid(tmp,43,c))

    def test_browser_parent_revocation_is_device_scoped(self):
        with tempfile.TemporaryDirectory() as tmp:
            w.initialize(tmp)
            central = w.issue(tmp,42,"backend")
            other = w.issue(tmp,42,"backend")
            desktop = w.issue(tmp,42,"desktop",parent_id=w.digest(central))
            board = w.issue(tmp,42,"live-board",parent_id=w.digest(central))
            unrelated = w.issue(tmp,42,"desktop",parent_id=w.digest(other))
            legacy = w.issue(tmp,42,"live-board")
            self.assertFalse(w.valid(tmp,42,legacy,require_browser_link=True))
            self.assertFalse(w.valid_realtime_session(tmp,42,w.digest(legacy)))
            self.assertTrue(w.valid(tmp,42,desktop,require_browser_link=True))
            self.assertTrue(w.valid(tmp,42,board))
            self.assertTrue(w.valid_realtime_session(tmp,42,w.digest(board)))
            self.assertTrue(w.revoke(tmp,42,w.digest(central)))
            self.assertFalse(w.valid(tmp,42,desktop))
            self.assertFalse(w.valid(tmp,42,board))
            self.assertFalse(w.valid_realtime_session(tmp,42,w.digest(board)))
            self.assertTrue(w.valid(tmp,42,unrelated))
            with self.assertRaises(ValueError):
                w.issue(tmp,42,"desktop",parent_id=w.digest(central))
            with self.assertRaises(ValueError):
                w.issue(tmp,43,"desktop",parent_id=w.digest(other))
            w.revoke(tmp,42,w.digest(legacy))
            self.assertEqual(len(w.list_sessions(tmp,42,unrelated)),2)

    def test_everyones_sessions_and_ending_them(self):
        with tempfile.TemporaryDirectory() as tmp:
            w.initialize(tmp)
            mine = w.issue(tmp,42,"admin")
            spare = w.issue(tmp,42,"mobile")
            central = w.issue(tmp,43,"backend")
            desktop = w.issue(tmp,43,"desktop",parent_id=w.digest(central))
            phone = w.issue(tmp,43,"mobile")
            listed = {row["id"]:row for row in w.list_all_sessions(tmp)}
            self.assertEqual(len(listed),5)
            self.assertEqual(listed[w.digest(desktop)]["parent"],w.digest(central))
            self.assertFalse({mine,spare,central,desktop,phone} & set(listed))
            self.assertEqual(w.family(tmp,w.digest(desktop)),{w.digest(desktop),w.digest(central)})
            self.assertEqual(w.revoke_user(tmp,43),3)
            self.assertFalse(w.valid(tmp,43,phone) or w.valid(tmp,43,desktop))
            self.assertTrue(w.valid(tmp,42,mine))
            self.assertEqual(w.revoke_user(tmp,42,keep=[w.digest(mine)]),1)
            self.assertTrue(w.valid(tmp,42,mine))
            self.assertFalse(w.valid(tmp,42,spare))

    def test_idle_sign_ins_end_as_one_browser(self):
        with tempfile.TemporaryDirectory() as tmp:
            w.initialize(tmp)
            central = w.issue(tmp,42,"backend")
            desktop = w.issue(tmp,42,"desktop",parent_id=w.digest(central))
            old = w.issue(tmp,42,"mobile")
            other = w.issue(tmp,43,"mobile")
            with w.connect(tmp,True) as conn:
                conn.execute("UPDATE sessions SET seen=seen-864000 WHERE id IN (?,?,?)",(w.digest(central),w.digest(old),w.digest(other)))
            self.assertEqual(w.revoke_idle(tmp,42,7,keep=[w.digest(old)]),0)
            self.assertEqual(w.revoke_idle(tmp,42,7),1)
            self.assertTrue(w.valid(tmp,42,desktop) and w.valid(tmp,43,other))
            self.assertFalse(w.valid(tmp,42,old))

    def test_legacy_grace_is_not_extended_on_restart(self):
        with tempfile.TemporaryDirectory() as tmp:
            with patch.object(w.time,"time",return_value=1000000):
                w.initialize(tmp)
                self.assertTrue(w.valid(tmp,42,None))
            with patch.object(w.time,"time",return_value=1000000+w.GRACE+1):
                w.initialize(tmp)
                self.assertFalse(w.valid(tmp,42,None))

    def test_login_throttle(self):
        with tempfile.TemporaryDirectory() as tmp:
            with patch.object(w.time,"time",return_value=1000000):
                self.assertTrue(w.attempt(tmp,"test",limit=2))
                self.assertTrue(w.attempt(tmp,"test",limit=2))
                self.assertFalse(w.attempt(tmp,"test",limit=2))
                self.assertTrue(w.attempt(tmp,"other",limit=2))
            with patch.object(w.time,"time",return_value=1000301):
                self.assertTrue(w.attempt(tmp,"test",limit=2))

    def test_totp_enrollment_and_replay(self):
        with tempfile.TemporaryDirectory() as tmp:
            w.initialize(tmp)
            with patch.object(w.time,"time",return_value=1000000):
                seed=w.enrollment(tmp,42,"key")
                self.assertFalse(w.enabled(tmp,42))
                code=w.code_at(seed,1000000//30)
                self.assertTrue(w.verify(tmp,42,"key",code,enroll=True))
                self.assertTrue(w.enabled(tmp,42))
                self.assertFalse(w.verify(tmp,42,"key",code))
                with self.assertRaises(ValueError):
                    w.enrollment(tmp,42,"key")
            with patch.object(w.time,"time",return_value=1000030):
                self.assertTrue(w.verify(tmp,42,"key",w.code_at(seed,1000030//30)))

    def test_rfc_totp_vector(self):
        # RFC 6238 SHA-1 vector, six-digit truncation.
        self.assertEqual(w.code_at("GEZDGNBVGY3TQOJQGEZDGNBVGY3TQOJQ",1),"287082")
