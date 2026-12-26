"""Legacy SSO/mobile storage adapter; keeps SQLite out of authentication routes.

Used by the existing runtime until the coordinated storage-engine switch.
"""
from contextlib import closing,contextmanager
from pathlib import Path
import sqlite3
import time


class LegacyAuthTokens:
    def __init__(self,data_dir,*,sso=False,mobile=False):
        self.root=Path(data_dir)
        self.root.mkdir(parents=True,exist_ok=True)
        if sso:
            with self.connection("web_sso_codes.sqlite3") as conn:
                conn.execute("CREATE TABLE IF NOT EXISTS codes (digest TEXT PRIMARY KEY, expires INTEGER NOT NULL)")
        if mobile:
            with self.connection("mobile_auth.sqlite3") as conn:
                conn.execute("CREATE TABLE IF NOT EXISTS mobile_tokens (hash TEXT PRIMARY KEY,user_id INTEGER NOT NULL,expires INTEGER NOT NULL)")
                conn.execute("CREATE TABLE IF NOT EXISTS mobile_codes (jti TEXT PRIMARY KEY,expires INTEGER NOT NULL)")
                conn.execute("CREATE INDEX IF NOT EXISTS mobile_tokens_expiry ON mobile_tokens(expires)")

    @contextmanager
    def connection(self,name):
        with closing(sqlite3.connect(self.root/name,timeout=10)) as conn,conn:
            yield conn

    def issue_sso(self,digest,expires):
        with self.connection("web_sso_codes.sqlite3") as conn:
            conn.execute("DELETE FROM codes WHERE expires<?",(int(time.time()),))
            conn.execute("INSERT INTO codes (digest,expires) VALUES(?,?)",(digest,expires))

    def consume_sso(self,digest):
        with self.connection("web_sso_codes.sqlite3") as conn:
            return conn.execute("DELETE FROM codes WHERE digest=? AND expires>=?",(digest,int(time.time()))).rowcount==1

    def issue_mobile_code(self,jti,expires):
        with self.connection("mobile_auth.sqlite3") as conn:
            conn.execute("DELETE FROM mobile_codes WHERE expires<?",(int(time.time()),))
            conn.execute("INSERT INTO mobile_codes(jti,expires) VALUES(?,?)",(jti,expires))

    def exchange_mobile_code(self,jti,uid,digest,expires):
        now=int(time.time())
        with self.connection("mobile_auth.sqlite3") as conn:
            if conn.execute("DELETE FROM mobile_codes WHERE jti=? AND expires>=?",(jti,now)).rowcount!=1:
                return False
            conn.execute("DELETE FROM mobile_tokens WHERE expires<?",(now,))
            conn.execute("INSERT INTO mobile_tokens(hash,user_id,expires) VALUES(?,?,?)",(digest,uid,expires))
            return True

    def mobile_uid(self,digest):
        with self.connection("mobile_auth.sqlite3") as conn:
            row=conn.execute("SELECT user_id FROM mobile_tokens WHERE hash=? AND expires>?",(digest,int(time.time()))).fetchone()
            return row[0] if row else None

    def revoke_mobile(self,digest):
        with self.connection("mobile_auth.sqlite3") as conn:
            conn.execute("DELETE FROM mobile_tokens WHERE hash=?",(digest,))
