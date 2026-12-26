"""Gunicorn factory for independent production API. Never promotes data."""
import atexit
import os
from urllib.parse import urlsplit
from flask import render_template
from api.native_app import create_production_app
from backend.infrastructure.postgres import Postgres
from backend.infrastructure.redis_presence import RedisPresence
from backend.infrastructure.native_attachment_bucket import NativeAttachmentBucket
from backend.infrastructure.native_providers import ObjectStore, ChatMedia, KnowledgeFiles, SupportFiles, TelegramProvider, private_bot_health
from backend.ai.workers_ai_client import WorkersAI
from backend.ai.parts_ai_lookup import search_part_images,search_provider_configured
from backend.storage import attachment_bucket

def create_app():
    if os.environ.get("KURTEX_RUNTIME")!="native-api-production" or os.environ.get("RAILWAY_SERVICE_NAME")!="kurtex-api":
        raise RuntimeError("Explicit native production API role required")
    if os.getenv("DATABASE_URL") or not attachment_bucket.enabled() or not search_provider_configured():
        raise RuntimeError("Explicit native database and external providers required")
    import_id=os.environ["KURTEX_NATIVE_IMPORT_ID"]
    sha=os.environ["RAILWAY_GIT_COMMIT_SHA"]
    token=os.environ["KURTEX_TELEGRAM_API_TOKEN"]
    origins=tuple(x.strip().rstrip("/") for x in os.environ["KURTEX_REALTIME_ORIGINS"].split(",") if x.strip())
    if not origins or any(urlsplit(x).scheme!="https" or not urlsplit(x).hostname or urlsplit(x).path or urlsplit(x).query or urlsplit(x).fragment or urlsplit(x).username for x in origins):
        raise RuntimeError("Explicit HTTPS frontend origins required")
    pg=Postgres(os.environ["KURTEX_DATABASE_URL"],private_only=True,min_size=1,max_size=12)
    pg.__enter__()
    presence=None
    try:
        presence=RedisPresence(os.environ["KURTEX_REDIS_URL"],os.environ["KURTEX_REDIS_NAMESPACE"],private_only=True)
        objects=ObjectStore()
        ai=WorkersAI.from_environment()
        if not ai.configured():raise RuntimeError('Explicit Workers AI configuration required')
        telegram=TelegramProvider(token)
        bot_url=os.environ["KURTEX_TELEGRAM_PRIVATE_URL"]
        def bot_health():return private_bot_health(bot_url)
        def readiness():
            return bool(presence.client.ping() and objects.ready())
        username=os.environ["KURTEX_BOT_USERNAME"].lstrip("@")
        def login(**values):
            return render_template("telegram_login.html",bot_username=username,login_endpoint="native_login",**values)
        app=create_production_app(pg,import_id=import_id,manifest=os.environ["KURTEX_FINAL_MANIFEST_SHA256"],release_sha=sha,
            session_secret=os.environ["KURTEX_SESSION_SECRET"],bot_token=token,render_login=login,media=ChatMedia(objects),
            attachment_storage=NativeAttachmentBucket(),presence=presence,ai_provider=ai,telegram_provider=telegram,
            support_files=SupportFiles(objects),knowledge_files=KnowledgeFiles(objects),part_search=search_part_images,bot_health=bot_health,readiness_probe=readiness)
        app.config["NATIVE_REALTIME_ORIGINS"]=origins
        atexit.register(pg.pool.close)
        atexit.register(presence.cache.close)
        return app
    except BaseException:
        if presence is not None:presence.cache.close()
        pg.pool.close()
        raise
