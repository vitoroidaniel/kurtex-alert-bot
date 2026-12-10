"""Run current API as an isolated HTTP process, with no production credentials or bot polling."""
import json
import os
from pathlib import Path
import secrets
import socket
import subprocess
import sys
import tempfile
import time
import unittest
from urllib.request import urlopen
from urllib.error import HTTPError, URLError

class IndependentApiSmokeTests(unittest.TestCase):
    def test_api_without_bot_or_background_worker(self):
        root=Path(__file__).resolve().parents[1]
        with tempfile.TemporaryDirectory() as folder:
            # Do not inherit Railway, Telegram, storage, AI or database credentials.
            env={k:os.environ[k] for k in ("PATH","HOME","LANG","LC_ALL","TZ") if k in os.environ}
            env.update(DATA_DIR=folder,KURTEX_BACKUP_DATA_DIR=folder,
                       API_SESSION_SECRET=secrets.token_urlsafe(32),PYTHONUNBUFFERED="1")
            subprocess.run([sys.executable,"-c",
                "from backend.storage import db; import os; c,_=db._ensure_ready(os.environ['DATA_DIR']); c.close()"],
                cwd=root,env=env,check=True,timeout=30,capture_output=True)
            with socket.socket() as sock:
                sock.bind(("127.0.0.1",0))
                port=sock.getsockname()[1]
            with tempfile.TemporaryFile() as logs:
                proc=subprocess.Popen([sys.executable,"-m","gunicorn","api.server:app",
                    "--bind",f"127.0.0.1:{port}","--workers","1","--threads","4","--timeout","30"],
                    cwd=root,env=env,stdout=logs,stderr=logs)
                base=f"http://127.0.0.1:{port}"
                try:
                    until=time.monotonic()+30
                    while time.monotonic()<until:
                        if proc.poll() is not None:
                            logs.seek(0)
                            self.fail("API process exited: "+logs.read().decode(errors="replace")[-3000:])
                        try:
                            with urlopen(base+"/health/ready",timeout=1) as response:
                                self.assertEqual(response.status,200)
                                self.assertEqual(json.load(response)["status"],"ready")
                                break
                        except (URLError,TimeoutError):
                            time.sleep(.2)
                    else:
                        logs.seek(0)
                        self.fail("API readiness timeout: "+logs.read().decode(errors="replace")[-3000:])
                    with self.assertRaises(HTTPError) as caught:
                        urlopen(base+"/api/developer/operations",timeout=3)
                    self.assertEqual(caught.exception.code,401)
                    self.assertFalse((Path(folder)/"bot_runtime.json").exists())
                    self.assertFalse((Path(folder)/"telegram_report_sessions.pickle").exists())
                finally:
                    proc.terminate()
                    try:proc.wait(timeout=10)
                    except subprocess.TimeoutExpired:
                        proc.kill();proc.wait(timeout=5)
