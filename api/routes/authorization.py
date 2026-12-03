"""HTTP authorization endpoints and request identity policy."""
from flask import jsonify, request, session
from backend.storage import db as kurtex_db
from backend.database.repositories.permissions import PermissionRepository
from backend.domains.authorization import (
    ROLE_PERMISSION_DEFAULTS, ROLE_PERMISSION_PAGES, PermissionService,
    PermissionUnavailable, website_role, effective_role,
)


def register_authorization(*, app, logger, data_dir):
    service = PermissionService(PermissionRepository(kurtex_db, data_dir), logger, kurtex_db.postgres_enabled)
    _load_role_permissions = service.load
    _save_role_permissions = service.save
    _website_role = website_role

    @app.errorhandler(PermissionUnavailable)
    def permissions_unavailable(error):
        return jsonify({"error":str(error)}),503

    def _current_viewer_role(session_user):
        from backend.storage.user_store import get_user
        return effective_role(session_user, get_user, strict=kurtex_db.postgres_enabled())

    def _current_allowed_pages():
        user = session.get("user") or {}
        role = _current_viewer_role(user)
        return _load_role_permissions().get(role, [])

    def _users_manager_only():
        user = session.get("user") or {}
        role = _current_viewer_role(user)
        if kurtex_db.postgres_enabled():
            return role in ("developer", "super_admin")
        raw_role = str(user.get("role") or "agent").lower()
        return role in ("developer", "super_admin") or raw_role in ("developer", "manager", "admin", "super_admin")

    def _developer_only():
        user = session.get("user") or {}
        if kurtex_db.postgres_enabled():
            return _current_viewer_role(user) == "developer"
        return user.get("role") == "developer" or _current_viewer_role(user) == "developer"

    @app.route("/api/developer/permissions", methods=["GET","PUT"])
    def api_developer_permissions():
        if not session.get("user"): return jsonify({"error":"unauthorized"}),401
        if not _users_manager_only(): return jsonify({"error":"forbidden"}),403
        is_dev = _developer_only()
        if request.method=="GET": return jsonify({"permissions":_load_role_permissions(),"pages":ROLE_PERMISSION_PAGES,"can_edit_manager":is_dev})
        payload=request.get_json(silent=True) or {}; incoming=payload.get("permissions") or {}
        if not isinstance(incoming,dict): return jsonify({"error":"Invalid permissions."}),400
        editable = ("agent", "super_admin") if is_dev else ("agent",)
        try:
            _save_role_permissions(incoming, editable_roles=editable)
        except ValueError as exc:
            return jsonify({"error":str(exc)}),400
        return jsonify({"ok":True,"permissions":_load_role_permissions(),"can_edit_manager":is_dev})


    return (
        ROLE_PERMISSION_DEFAULTS, ROLE_PERMISSION_PAGES, _load_role_permissions,
        _save_role_permissions, _website_role, _current_allowed_pages,
        _users_manager_only, api_developer_permissions, _developer_only, _current_viewer_role,
    )
