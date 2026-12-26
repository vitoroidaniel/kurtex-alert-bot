"""Folders with original files on the old volume, and where each of them lives in the bucket."""
from typing import NamedTuple

from backend.infrastructure.native_providers import DIGEST,SUPPORT_KEY
from backend.storage.knowledge_files import NAME as KNOWLEDGE_KEY


class Kind(NamedTuple):
    domain:str
    prefix:str
    limit:int
    pattern:object
    required:bool  # the folder of knowledge files exists only after the first import with an original


KINDS={
    "ai-media":Kind("ai","ai-media/v1/",80*1024*1024,DIGEST,True),
    "feedback_uploads":Kind("support","support/v1/",10*1024*1024,SUPPORT_KEY,True),
    "ai_knowledge_files":Kind("knowledge","knowledge/v1/",10*1024*1024,KNOWLEDGE_KEY,False),
}


def directory(root,folder):
    return ai_directory(root) if folder=="ai-media" else root/folder


def ai_directory(root):
    legacy=root/"ai_media"
    bundle=root/"ai-media"
    if legacy.is_symlink() or bundle.is_symlink():raise ValueError("Symlink AI media root forbidden")
    if legacy.exists() and bundle.exists():raise ValueError("Ambiguous AI media roots")
    path=legacy if legacy.exists() else bundle
    if path.exists() and not path.is_dir():raise ValueError("Invalid AI media root")
    return path
