import hashlib
import hmac
import time
import unittest
from unittest.mock import Mock
from flask import Flask
from api.native_login import verify_telegram
from api.native_request_limits import check_request_limit
from backend.infrastructure.cache import Cache
class NativeSecurityPolicyTests(unittest.TestCase):
    def test_widget_assertion_freshness_and_shape(self):
        token="offline-fixture"
        def signed(**values):
            data={"id":101,"auth_date":int(time.time()),**values}
            data["hash"]=hmac.new(hashlib.sha256(token.encode()).digest(),"\n".join(f"{k}={v}" for k,v in sorted(data.items())).encode(),hashlib.sha256).hexdigest()
            return data
        self.assertTrue(verify_telegram(signed(first_name="Fixture"),token))
        self.assertFalse(verify_telegram(signed(auth_date=int(time.time())-301),token))
        self.assertFalse(verify_telegram(signed(first_name="fixture\nusername=other"),token))
        self.assertFalse(verify_telegram(signed(unexpected="value"),token))
    def test_expensive_routes_share_rate_budget_and_fail_closed(self):
        app=Flask(__name__)
        security=Mock()
        with app.app_context():
            security.attempt.return_value=True
            self.assertIsNone(check_request_limit(security,101,"api_ai_native_generate","POST"))
            self.assertIsNone(check_request_limit(security,101,"api_ai_native_followups","POST"))
            self.assertEqual(security.attempt.call_args_list[0],security.attempt.call_args_list[1])
            security.attempt.return_value=False
            result=check_request_limit(security,101,"api_ai_native_generate","POST")
            self.assertEqual(result.status_code,429);self.assertEqual(result.headers["Retry-After"],"60")
            security.attempt.side_effect=RuntimeError("fixture")
            self.assertEqual(check_request_limit(security,101,"api_ai_native_generate","POST")[1],503)
            self.assertIsNone(check_request_limit(security,101,"api_cases","GET"))
    def test_redis_uri_overrides_rejected_without_connection(self):
        for suffix in ("?host=other","?socket_timeout=1000","?max_connections=10000","?db=1","#fragment"):
            with self.assertRaises(ValueError):Cache("redis://redis.railway.internal:6379/0"+suffix,"fixture",private_only=True)
