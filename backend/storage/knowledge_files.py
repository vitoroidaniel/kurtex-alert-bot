"""Originals of imported knowledge entries, kept as private files beside the documents."""
import re

NAME = re.compile(r"[0-9a-f]{32}\.[a-z]{2,4}")


class KnowledgeFiles:
    def __init__(self, folder):
        self._folder = folder

    def _path(self, item):
        name = str((item or {}).get("file") or "")
        path = self._folder() / name
        return path if NAME.fullmatch(name) and path.is_file() else None

    def read(self, item):
        """(bytes, extension) of the original, or None when it was not kept."""
        path = self._path(item)
        return (path.read_bytes(), path.suffix) if path else None

    def keep(self, item, raw, ext):
        """Store the original of an entry. The entry must be saved afterwards."""
        folder = self._folder()
        folder.mkdir(parents=True, exist_ok=True)
        old, name = self._path(item), str(item["id"]) + ext
        (folder / name).write_bytes(raw)
        item["file"], item["file_size"] = name, len(raw)
        if old and old.name != name:
            old.unlink(missing_ok=True)

    def drop(self, item):
        path = self._path(item)
        if path:
            path.unlink(missing_ok=True)
