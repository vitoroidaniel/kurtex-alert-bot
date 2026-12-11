"""Distributed ephemeral presence. Redis never owns durable business records."""
import json
import time
import re
import secrets
from functools import lru_cache
import os

from backend.infrastructure.cache import Cache

HEARTBEAT_TTL = 50

# The owner check and update are atomic. The sorted index is pruned on writes
# and reads; each payload also expires independently even when traffic stops.
HEARTBEAT = """
local old = redis.call('GET', KEYS[1])
if old and tostring(cjson.decode(old).user_id) ~= ARGV[1] then return 0 end
redis.call('ZREMRANGEBYSCORE', KEYS[2], '-inf', ARGV[4])
if not redis.call('ZSCORE', KEYS[2], KEYS[1]) and redis.call('ZCARD', KEYS[2]) >= 2000 then return 0 end
redis.call('SET', KEYS[1], ARGV[2], 'EX', ARGV[3])
redis.call('ZADD', KEYS[2], ARGV[5], KEYS[1])
redis.call('EXPIRE', KEYS[2], 120)
return 1
"""
REMOVE = """
local old = redis.call('GET', KEYS[1])
if not old then return 0 end
if ARGV[1] ~= '' and tostring(cjson.decode(old).user_id) ~= ARGV[1] then return 0 end
redis.call('DEL', KEYS[1])
redis.call('ZREM', KEYS[2], KEYS[1])
return 1
"""
SNAPSHOT = """
redis.call('ZREMRANGEBYSCORE', KEYS[1], '-inf', ARGV[1])
local keys = redis.call('ZREVRANGE', KEYS[1], 0, 1999)
local rows = {}
for _, key in ipairs(keys) do
    local value = redis.call('GET', key)
    if value then table.insert(rows, value) else redis.call('ZREM', KEYS[1], key) end
end
return rows
"""


class RedisPresence:
    def __init__(self, url, namespace, private_only=True):
        self.cache = Cache(url, namespace, private_only=private_only)
        self.client = self.cache.client
        self.index = self.cache.key("presence:index")
        self.sequence = self.cache.key("presence:sequence")

    def key(self, key):
        return self.cache.key(key)

    def heartbeat(self, session_id, record):
        now = time.time()
        item = dict(record, updated_at=now)
        return bool(self.client.eval(HEARTBEAT, 2, self.cache.key("presence:" + session_id),
                                     self.index, str(record["user_id"]), json.dumps(item, ensure_ascii=False),
                                     HEARTBEAT_TTL, now, now + HEARTBEAT_TTL))

    def remove(self, session_id, user_id=None):
        return bool(self.client.eval(REMOVE, 2, self.cache.key("presence:" + session_id),
                                     self.index, "" if user_id is None else str(user_id)))

    def rows(self, scope):
        values = self.client.eval(SNAPSHOT, 1, self.index, time.time())
        return [item for raw in values if (item := json.loads(raw))["workspace"] == scope]

    def bump(self):
        with self.client.pipeline(transaction=True) as pipe:
            result = pipe.incr(self.sequence).expire(self.sequence, 120).execute()
        return int(result[0])

    def issue_ticket(self,record):
        token=secrets.token_urlsafe(32)
        if not self.client.set(self.cache.key("ws-ticket:"+token),json.dumps(record),ex=45,nx=True):
            raise RuntimeError("Realtime ticket collision")
        return token

    def consume_ticket(self,token):
        if not isinstance(token,str) or not re.fullmatch(r"[A-Za-z0-9_-]{43}",token):return None
        raw=self.client.getdel(self.cache.key("ws-ticket:"+token))
        return json.loads(raw) if raw else None

    def cursor(self):
        return int(self.client.get(self.sequence) or 0)


@lru_cache(maxsize=1)
def configured_presence():
    """Explicit opt-in; no automatic SQLite fallback when Redis is configured."""
    engine = os.environ.get("KURTEX_PRESENCE_ENGINE", "sqlite").strip().lower()
    if engine == "sqlite":
        return None
    if engine != "redis":
        raise ValueError("Invalid presence engine")
    return RedisPresence(os.environ["KURTEX_REDIS_URL"],
                         os.environ.get("KURTEX_REDIS_NAMESPACE", "kurtex"),
                         private_only=True)
