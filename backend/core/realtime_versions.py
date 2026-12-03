"""Short-lived shared version cache for real-time polling only.

SQLite stays authoritative. No user data, presence payloads or events are cached.
"""
import hashlib
import os
import threading
import time
from backend.storage import db

TTL_MS = 600
_lock = threading.Lock()
_client = None
_pid = None
_retry_at = 0.0

def _redis():
    global _client,_pid
    pid=os.getpid()
    with _lock:
        if _pid != pid:
            _client=None
            _pid=pid
        if _client is None:
            import redis
            _client=redis.Redis.from_url(os.environ["KURTEX_REALTIME_REDIS_URL"],
                socket_connect_timeout=0.25,socket_timeout=0.25,
                retry_on_timeout=False,max_connections=64,decode_responses=True)
        return _client

def stream_version(key,data_dir):
    global _retry_at
    if key not in ("cases_version","workspace_presence_version"):
        raise ValueError("Unsupported stream version")
    if not os.getenv("KURTEX_REALTIME_REDIS_URL") or time.monotonic() < _retry_at:
        return db.get_version(key,data_dir)
    namespace=hashlib.sha256((os.getenv("RAILWAY_ENVIRONMENT_ID","local")+":"+str(data_dir)).encode()).hexdigest()[:20]
    cache_key="kurtex:v2:"+namespace+":"+key
    try:
        client=_redis()
        value=client.get(cache_key)
        if value is not None:
            return int(value)
    except Exception:
        _retry_at=time.monotonic()+5
        return db.get_version(key,data_dir)
    value=db.get_version(key,data_dir)
    try:
        client.set(cache_key,str(value),px=TTL_MS,nx=True)
    except Exception:
        _retry_at=time.monotonic()+5
    return value
