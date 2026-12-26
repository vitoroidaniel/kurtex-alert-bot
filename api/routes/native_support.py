"""Bugs & Updates on PostgreSQL: the shared routes with private object storage."""
from flask import g

from api.routes import my_reports, support
from api.routes.native_common import website_role


class NoFiles:
    """Without a verified bucket nothing is accepted or shown."""

    def _refuse(self, *_):
        raise RuntimeError("Verified support file storage unavailable")
    put = read = _refuse


def register(app, services, *, support_files=None, telegram=None, ai_configured=lambda: False, ai_call=None):
    def telegram_file(file_id):
        if telegram is None:
            raise RuntimeError("Telegram media provider unavailable")
        return telegram.download(file_id)[0]
    routes = support.register(
        app, app.logger, lambda: None, website_role, lambda: g.native_pages, ai_configured, ai_call,
        lambda: telegram is not None, files=support_files or NoFiles(), telegram_file=telegram_file)
    csrf_error = routes[2]
    my_reports.register(app, csrf_error, lambda: services.chats.read_versioned(str(g.native_actor["id"]))[0], website_role, app.logger)
    return csrf_error
