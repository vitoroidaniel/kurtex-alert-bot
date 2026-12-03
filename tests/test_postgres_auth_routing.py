import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock,patch
from backend import web_account_codes as codes, web_remember_grants as grants

class RuntimeRoutingTests(unittest.TestCase):
    def test_all_auth_operations_route_to_postgres(self):
        with tempfile.TemporaryDirectory() as temp, patch.dict(os.environ,{"KURTEX_RUNTIME_DATABASE_URL":"fixture"}):
            root=Path(temp)
            auth=Mock()
            with patch.object(codes,"_pg",return_value=auth),patch.object(grants,"_pg",return_value=auth):
                codes.issue_code(root,7)
                codes.consume_code(root,"test",7)
                codes.track_message(root,1,2)
                codes.due_messages(root)
                codes.forget_message(root,1,2)
                grants.issue(root,7)
                grants.active(root,7,"test")
                grants.consume(root,7,"test")
                grants.revoke(root,7,"test")
            auth.issue_code.assert_called_once_with(7)
            auth.consume_code.assert_called_once_with("test",7)
            auth.track_code_message.assert_called_once_with(1,2)
            auth.due_code_messages.assert_called_once_with()
            auth.forget_code_message.assert_called_once_with(1,2)
            auth.issue_grant.assert_called_once_with(7)
            auth.active_grant.assert_called_once_with(7,"test")
            auth.consume_grant.assert_called_once_with(7,"test")
            auth.revoke_grant.assert_called_once_with(7,"test")
            self.assertEqual(list(root.iterdir()),[])

    def test_database_error_does_not_fall_back(self):
        with tempfile.TemporaryDirectory() as temp,patch.dict(os.environ,{"KURTEX_RUNTIME_DATABASE_URL":"fixture"}):
            root=Path(temp)
            auth=Mock()
            auth.issue_code.side_effect=RuntimeError("unavailable")
            with patch.object(codes,"_pg",return_value=auth):
                with self.assertRaises(RuntimeError):
                    codes.issue_code(root,7)
            self.assertEqual(list(root.iterdir()),[])
