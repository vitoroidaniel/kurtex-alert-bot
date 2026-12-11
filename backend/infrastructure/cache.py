"""Optional Redis cache; never use cached values as authoritative financial data."""
from urllib.parse import urlsplit,parse_qsl
import re

class Cache:
    def __init__(self,url,namespace,private_only=False):
        from redis import Redis
        parsed=urlsplit(url)
        if parsed.scheme not in ("redis","rediss") or not parsed.hostname:
            raise ValueError("A Redis connection URL is required")
        # Redis.from_url accepts query overrides including connection settings.
        # Keep runtime destination and bounded pool/timeouts under our control.
        if parsed.query or parsed.fragment or parsed.path not in ("","/","/0"):
            raise ValueError("Explicit Redis database zero URL without overrides required")
        if private_only and not parsed.hostname.endswith(".railway.internal"):
            raise ValueError("Validation requires Railway private networking")
        if not re.fullmatch(r"[a-zA-Z0-9:_-]{1,96}",namespace):
            raise ValueError("Invalid cache namespace")
        self.namespace=namespace
        self.client=Redis.from_url(url,socket_connect_timeout=2,socket_timeout=2,
                                   max_connections=8,decode_responses=True)

    def key(self,key):
        if not re.fullmatch(r"[a-zA-Z0-9:_-]{1,128}",key):
            raise ValueError("Invalid cache key")
        return self.namespace+":"+key

    def get(self,key):
        from redis.exceptions import RedisError
        try:return self.client.get(self.key(key))
        except RedisError:return None

    def set(self,key,value,ttl=60):
        from redis.exceptions import RedisError
        if not isinstance(ttl,int) or not 1<=ttl<=3600:raise ValueError("Invalid cache TTL")
        try:return bool(self.client.set(self.key(key),value,ex=ttl))
        except RedisError:return False

    def close(self):
        self.client.close()
