"""Application factory and per-instance dependency isolation."""
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from api.app import create_app
from api.runtime import RuntimeSettings


class AppFactoryTests(TestCase):
    def test_fresh_application_instances(self):
        with TemporaryDirectory() as left, TemporaryDirectory() as right:
            a = create_app(RuntimeSettings(Path(left), 8080, 16, 120, 25, False))
            b = create_app(RuntimeSettings(Path(right), 8080, 16, 120, 25, False))
            x, y = a.extensions["kurtex_context"], b.extensions["kurtex_context"]
            self.assertIsNot(a, b)
            self.assertIsNot(x.chat_store, y.chat_store)
            self.assertIsNot(x._stats_cache, y._stats_cache)
            self.assertIsNot(x._ai_user_locks, y._ai_user_locks)
            self.assertEqual(x.DATA_DIR, Path(left))
            self.assertEqual(y.DATA_DIR, Path(right))
            self.assertEqual({str(r) for r in a.url_map.iter_rules()},
                             {str(r) for r in b.url_map.iter_rules()})
            self.assertEqual(a.test_client().get("/health").status_code, 200)
            self.assertEqual(b.test_client().get("/health").status_code, 200)
