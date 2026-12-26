"""Compose chat HTTP operations with PostgreSQL revision fencing."""
from flask import g,jsonify
from backend.ai.ai_chat_store import ChatConflict
from backend.ai.chat_media import extract_chat_file
from backend.ai.chat_text import _ai_own_attachments
from backend.ai.ai_video import MAX_VIDEO_BYTES
from backend.core.app_time import chicago_now
from backend.core.chat_presentation import chat_title,strip_live_board_context
from api.routes import ai_chats


def owner():
    return str(g.native_actor["id"])

def read_chats(store):
    key=owner()
    chats,revision=store.read_versioned(key)
    g.native_chat_revision=(key,revision)
    return chats

def save_chats(store,chats):
    """Only over the version this request has read."""
    key=owner()
    state=getattr(g,"native_chat_revision",None)
    if not state or state[0]!=key:
        raise ChatConflict("Reload chat before saving.")
    g.native_chat_revision=(key,store.save(key,chats,expected_revision=state[1]))


def register(app,store,knowledge,*,configured=lambda:False,model=lambda:"",video=None,transcribe=None):
    def unavailable(*args,**kwargs):
        raise ValueError("Media processing provider is unavailable.")
    def extract(file):
        return extract_chat_file(file,store,video or unavailable,transcribe or unavailable,MAX_VIDEO_BYTES)
    @app.errorhandler(ChatConflict)
    def conflict(exc):
        return jsonify(error=str(exc)),409
    ai_chats.register(app,app.logger,lambda fn:fn,lambda:read_chats(store),lambda chats:save_chats(store,chats),chat_title,
        lambda:chicago_now().isoformat(timespec="seconds"),strip_live_board_context,knowledge,extract,
        lambda:store,configured,model,lambda:g.native_actor["role"]=="developer",transcribe or unavailable,own_attachments=_ai_own_attachments)
