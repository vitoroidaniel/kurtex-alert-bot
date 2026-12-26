"""Files of Bugs & Updates: private, under a random name, outside the web root."""
import secrets

TYPES = {"image/png": ".png", "image/jpeg": ".jpg", "image/webp": ".webp", "application/pdf": ".pdf"}


class FeedbackFiles:
    def __init__(self, folder):
        self._folder = folder

    def put(self, raw, mime):
        folder = self._folder()
        folder.mkdir(parents=True, exist_ok=True)
        key = secrets.token_hex(20) + TYPES[mime]
        with (folder / key).open("xb") as target:
            target.write(raw)
        return key

    def read(self, key, limit):
        with (self._folder() / key).open("rb") as source:
            raw = source.read(limit + 1)
        if len(raw) > limit:
            raise OverflowError("Attachment exceeds display limit.")
        return raw

    def drop(self, key):
        (self._folder() / key).unlink(missing_ok=True)
