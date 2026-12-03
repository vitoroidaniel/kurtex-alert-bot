import unittest
from unittest.mock import patch

from scripts import railway_start


class RailwayStartTests(unittest.TestCase):
    @patch("scripts.railway_start.runpy.run_module")
    def test_each_configured_environment_starts_its_own_entry_point(self, run_module):
        scenarios = [
            ("b34e4565-81c2-4626-acd4-8437ef1dc77f", "2af7bf16-bac3-463f-a080-1fbd2148ee22", "scripts.staging_bootstrap"),
            ("67f3b162-478d-4303-b09a-efcea775d820", "8cff7159-f2d6-4a23-a4df-700bff19b3c4", "bot"),
        ]
        for project_id, environment_id, module in scenarios:
            with self.subTest(module=module), patch.dict("os.environ", {
                "RAILWAY_PROJECT_ID": project_id,
                "RAILWAY_ENVIRONMENT_ID": environment_id,
            }, clear=True):
                railway_start.main()
                run_module.assert_called_once_with(module, run_name="__main__")
                run_module.reset_mock()

    @patch("scripts.railway_start.runpy.run_module")
    def test_unknown_environment_cannot_start_a_poller(self, run_module):
        with patch.dict("os.environ", {}, clear=True):
            with self.assertRaisesRegex(RuntimeError, "unknown environment"):
                railway_start.main()
        run_module.assert_not_called()
