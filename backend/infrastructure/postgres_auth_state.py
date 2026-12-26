"""Native authentication tokens on an isolated, migrated auxiliary schema.

Only hashes are persisted for browser grants and account codes. Mobile code
consumption and bearer issuance commit together. No SQLite fallback.
"""
import hashlib
import re
import secrets
import time
from psycopg import sql
from backend.web_account_codes import CODE_TTL, CODE_LENGTH, ALPHABET
from backend.web_remember_grants import TTL, _digest, _valid


class PostgresAuthState:
    def __init__(self,pg,schema):
        if not re.fullmatch(r"kurtex_aux_[a-f0-9]{32}",schema):
            raise ValueError("Only isolated auxiliary schemas are supported")
        self.pg=pg
        self.schema=schema
        self.grants=sql.Identifier(schema,"web_remember_grants_grants")
        self.codes=sql.Identifier(schema,"web_account_codes_web_codes")
        self.messages=sql.Identifier(schema,"web_account_codes_web_code_messages")
        self.sso=sql.Identifier(schema,"web_sso_codes_codes")
        self.mobile_codes=sql.Identifier(schema,"mobile_auth_mobile_codes")
        self.mobile_tokens=sql.Identifier(schema,"mobile_auth_mobile_tokens")

    def issue_grant(self,uid):
        token=secrets.token_urlsafe(32)
        now=int(time.time())
        with self.pg.transaction() as conn:
            conn.execute(sql.SQL("DELETE FROM {} WHERE expires<=%s").format(self.grants),(now,))
            conn.execute(sql.SQL("INSERT INTO {} (digest,uid,expires) VALUES(%s,%s,%s)").format(self.grants),
                         (_digest(token),int(uid),now+TTL))
        return token

    def active_grant(self,uid,token):
        if not _valid(token):
            return False
        with self.pg.transaction(read_only=True) as conn:
            return conn.execute(sql.SQL("SELECT 1 FROM {} WHERE digest=%s AND uid=%s AND expires>%s").format(self.grants),
                                (_digest(token),int(uid),int(time.time()))).fetchone() is not None

    def consume_grant(self,uid,token):
        if not _valid(token):
            return False
        with self.pg.transaction() as conn:
            return conn.execute(sql.SQL("DELETE FROM {} WHERE digest=%s AND uid=%s AND expires>%s").format(self.grants),
                                (_digest(token),int(uid),int(time.time()))).rowcount==1

    def revoke_grant(self,uid,token):
        if _valid(token):
            with self.pg.transaction() as conn:
                conn.execute(sql.SQL("DELETE FROM {} WHERE digest=%s AND uid=%s").format(self.grants),(_digest(token),int(uid)))

    def issue_code(self,uid):
        uid=int(uid)
        with self.pg.transaction() as conn:
            conn.execute("SELECT pg_advisory_xact_lock(hashtextextended(%s,0))",(self.schema+":account-code:"+str(uid),))
            conn.execute(sql.SQL("DELETE FROM {} WHERE expires<%s OR uid=%s").format(self.codes),(int(time.time()),uid))
            for _ in range(10):
                code="".join(secrets.choice(ALPHABET) for _ in range(CODE_LENGTH))
                row=conn.execute(sql.SQL("INSERT INTO {} (digest,uid,expires) VALUES(%s,%s,%s) ON CONFLICT(digest) DO NOTHING RETURNING digest")
                                 .format(self.codes),(hashlib.sha256(code.encode()).hexdigest(),uid,int(time.time())+CODE_TTL)).fetchone()
                if row:
                    return code
            raise RuntimeError("Unable to generate a unique code")

    def consume_code(self,code,expected_uid=None):
        if not isinstance(code,str) or len(code)>64:
            return None
        code=code.strip()
        if len(code)!=32:
            code=code.replace("-","").replace(" ","").upper()
            if len(code)!=CODE_LENGTH or any(c not in ALPHABET for c in code):
                return None
        digest=hashlib.sha256(code.encode()).hexdigest()
        with self.pg.transaction() as conn:
            query=sql.SQL("DELETE FROM {} WHERE digest=%s AND expires>=%s").format(self.codes)
            args=[digest,int(time.time())]
            if expected_uid is not None:
                query+=sql.SQL(" AND uid=%s")
                args.append(int(expected_uid))
            row=conn.execute(query+sql.SQL(" RETURNING uid"),args).fetchone()
            return row["uid"] if row else None

    def track_message(self,chat_id,message_id):
        with self.pg.transaction() as conn:
            conn.execute(sql.SQL("INSERT INTO {} (chat_id,message_id,expires) VALUES(%s,%s,%s) "
                                 "ON CONFLICT(chat_id,message_id) DO UPDATE SET expires=excluded.expires").format(self.messages),
                         (int(chat_id),int(message_id),int(time.time())+CODE_TTL))

    def due_messages(self):
        now=int(time.time())
        with self.pg.transaction() as conn:
            conn.execute(sql.SQL("DELETE FROM {} WHERE expires<%s").format(self.codes),(now,))
            conn.execute(sql.SQL("DELETE FROM {} WHERE expires<%s").format(self.messages),(now-47*3600,))
            rows=conn.execute(sql.SQL("SELECT chat_id,message_id FROM {} WHERE expires<=%s ORDER BY expires LIMIT 100").format(self.messages),(now,))
            return [(row["chat_id"],row["message_id"]) for row in rows]

    def forget_message(self,chat_id,message_id):
        with self.pg.transaction() as conn:
            conn.execute(sql.SQL("DELETE FROM {} WHERE chat_id=%s AND message_id=%s").format(self.messages),(int(chat_id),int(message_id)))

    def issue_sso(self,digest,expires):
        with self.pg.transaction() as conn:
            conn.execute(sql.SQL("DELETE FROM {} WHERE expires<%s").format(self.sso),(int(time.time()),))
            conn.execute(sql.SQL("INSERT INTO {} (digest,expires) VALUES(%s,%s)").format(self.sso),(digest,expires))

    def consume_sso(self,digest):
        with self.pg.transaction() as conn:
            return conn.execute(sql.SQL("DELETE FROM {} WHERE digest=%s AND expires>=%s").format(self.sso),
                                (digest,int(time.time()))).rowcount==1

    def issue_mobile_code(self,jti,expires):
        with self.pg.transaction() as conn:
            conn.execute(sql.SQL("DELETE FROM {} WHERE expires<%s").format(self.mobile_codes),(int(time.time()),))
            conn.execute(sql.SQL("INSERT INTO {} (jti,expires) VALUES(%s,%s)").format(self.mobile_codes),(jti,expires))

    def exchange_mobile_code(self,jti,uid,digest,expires):
        now=int(time.time())
        with self.pg.transaction() as conn:
            if conn.execute(sql.SQL("DELETE FROM {} WHERE jti=%s AND expires>=%s").format(self.mobile_codes),(jti,now)).rowcount!=1:
                return False
            conn.execute(sql.SQL("DELETE FROM {} WHERE expires<%s").format(self.mobile_tokens),(now,))
            conn.execute(sql.SQL("INSERT INTO {} (hash,user_id,expires) VALUES(%s,%s,%s)").format(self.mobile_tokens),(digest,int(uid),expires))
            return True

    def mobile_uid(self,digest):
        with self.pg.transaction(read_only=True) as conn:
            row=conn.execute(sql.SQL("SELECT user_id FROM {} WHERE hash=%s AND expires>%s").format(self.mobile_tokens),(digest,int(time.time()))).fetchone()
            return row["user_id"] if row else None

    def revoke_mobile(self,digest):
        with self.pg.transaction() as conn:
            conn.execute(sql.SQL("DELETE FROM {} WHERE hash=%s").format(self.mobile_tokens),(digest,))
