import os,unittest
from unittest.mock import patch,Mock
from backend.core.admin_control import reporting_allowed
class ControlTests(unittest.TestCase):
    def test_disabled(self):
        with patch.dict(os.environ,{"ADMIN_CONTROL_URL":"","ADMIN_CONTROL_TOKEN":""}):self.assertTrue(reporting_allowed())
    @patch("backend.core.admin_control.requests.get")
    def test_maintenance(self,get):
        with patch.dict(os.environ,{"ADMIN_CONTROL_URL":"https://admin.example.test","ADMIN_CONTROL_TOKEN":"x"*32}):
            get.return_value=Mock(status_code=200)
            get.return_value.json.return_value={"active":True,"write_block":False}
            self.assertFalse(reporting_allowed())
            get.return_value.json.return_value={"active":False,"write_block":False}
            self.assertTrue(reporting_allowed())
            get.side_effect=__import__("requests").Timeout()
            self.assertFalse(reporting_allowed())
