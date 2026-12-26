"""Lets the shared stores and routes of the application use the PostgreSQL import during a request."""
from contextlib import contextmanager

from backend.ai.parts.identity import identity_from
from backend.storage import db


class _Body:
    """A streamed answer is produced after the view returned, so every part of it needs the database again."""

    def __init__(self, stores, body):
        self._stores, self._body, self._parts = stores, body, iter(body)

    def __iter__(self):
        return self

    def __next__(self):
        with self._stores():
            return next(self._parts)

    def close(self):
        if hasattr(self._body, "close"):
            with self._stores():
                self._body.close()


def bind(app, services):
    database = services.parts.catalog.stores

    @contextmanager
    def stores():
        with db.using_database(database), identity_from(services.parts.catalog.get_verified_identity):
            yield
    inner = app.wsgi_app

    def application(environ, start_response):
        with stores():
            return _Body(stores, inner(environ, start_response))
    app.wsgi_app = application
    return stores
