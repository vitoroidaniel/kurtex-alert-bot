import unittest
from unittest.mock import patch, Mock
from backend.storage import db
from backend.core import realtime_versions

class V2RedisTests(unittest.TestCase):
    def test_cache_hit_miss_and_fallback(self):
        client=Mock()
        with patch.dict("os.environ",{"KURTEX_REALTIME_REDIS_URL":"redis://example"}), patch.object(realtime_versions,"_retry_at",0), patch.object(realtime_versions,"_redis",return_value=client), patch.object(db,"get_version",return_value=42) as read:
            client.get.return_value="41"
            self.assertEqual(realtime_versions.stream_version("cases_version","/tmp/test"),41)
            read.assert_not_called()
            client.get.return_value=None
            self.assertEqual(realtime_versions.stream_version("cases_version","/tmp/test"),42)
            client.set.assert_called_once()
            client.get.side_effect=OSError("offline")
            self.assertEqual(realtime_versions.stream_version("cases_version","/tmp/test"),42)

    def test_disabled_redis_reads_authoritative_store(self):
        with patch.dict("os.environ",{"KURTEX_REALTIME_REDIS_URL":""}), patch.object(db,"get_version",return_value=7):
            self.assertEqual(realtime_versions.stream_version("workspace_presence_version","/tmp/test"),7)
