"""Explicit process-wide Telegram storage bindings.

All handler functions resolve the same bound repository set. The legacy runtime
remains the default until startup explicitly binds a verified native service set.
Native selection never falls back to SQLite if a repository operation fails.
"""
import asyncio
from types import SimpleNamespace

_native=None
_bound=False

def bind_native(services):
    global _native,_bound
    if _bound:
        raise RuntimeError("Telegram repositories already bound")
    from backend.infrastructure.postgres_telegram_queries import PostgresTelegramQueries
    queries=PostgresTelegramQueries(services.lifecycle.pg,"kurtex_domain_"+services.import_id)
    _native=SimpleNamespace(lifecycle=services.lifecycle,queries=queries,alerts=services.alerts,
                            roster=services.roster,tokens=services.tokens)
    _bound=True

def _repository(group):
    if _native is not None:
        return getattr(_native,group)
    if group in ("lifecycle","queries","alerts"):
        from backend.storage import case_store
        return case_store
    if group=="roster":
        from backend.storage import user_store
        return user_store
    raise RuntimeError("Unsupported Telegram repository")

def _async(group,name):
    async def invoke(*args,**kwargs):
        return await asyncio.to_thread(getattr(_repository(group),name),*args,**kwargs)
    return invoke

def _sync(group,name):
    def invoke(*args,**kwargs):
        return getattr(_repository(group),name)(*args,**kwargs)
    return invoke

async_create_case=_async("lifecycle","create_case")
async def async_create_alert_case(case_id,driver_name,driver_username,group_name,description,alert_record):
    return await async_create_case(case_id,driver_name,driver_username,group_name,description,
                                   alert_record=alert_record)

async_save_unassigned_alert_delivery=_async("alerts","save_unassigned_alert_delivery")
async_assign_case=_async("lifecycle","assign_case")
async_get_case=_async("lifecycle","get_case")
async_save_maintenance_report=_async("lifecycle","save_maintenance_report")
async_close_case=_async("lifecycle","close_case")
async_mark_missed=_async("lifecycle","mark_missed")
async_set_report_msg_id=_async("lifecycle","set_report_msg_id")
async_get_active_case_for_agent=_async("queries","get_active_case_for_agent")
async_get_active_cases_for_agent=_async("queries","get_active_cases_for_agent")
async_get_agent_cases_page_data=_async("queries","get_agent_cases_page_data")
async_get_all_cases_for_agent=_async("queries","get_all_cases_for_agent")
async_get_cases_for_agent_today=_async("queries","get_cases_for_agent_today")
async_get_cases_between=_async("queries","get_cases_between")
async_get_cases_this_week=_async("queries","get_cases_this_week")
async_get_cases_today=_async("queries","get_cases_today")
async_get_untouched_unassigned_cases=_async("queries","get_untouched_unassigned_cases")
async_upsert_active_alert=_async("alerts","upsert_active_alert")
async_delete_active_alert=_async("alerts","delete_active_alert")
load_active_alerts=_sync("alerts","load_active_alerts")
get_user=_sync("roster","get_user")
get_all_users=_sync("roster","get_all_users")
get_all_user_dicts=_sync("roster","get_all_user_dicts")
is_authorized=_sync("roster","is_authorized")
has_role=_sync("roster","has_role")
add_user=_sync("roster","add_user")
remove_user=_sync("roster","remove_user")
edit_role=_sync("roster","edit_role")
sync_telegram_username=_sync("roster","sync_telegram_username")
VALID_ROLES={"developer","super_admin","agent"}

def get_on_shift_state(now_utc=None):
    if _native is not None:
        return _native.roster.get_on_shift_state(now_utc)
    from backend.storage.shift_store import get_on_shift_state as read
    return read(now_utc)

def get_all_admins():
    return [u for u in get_all_user_dicts() if u["role"] in ("super_admin","agent")]

def get_on_shift_admins(now_utc=None):
    return get_on_shift_state(now_utc)["on_duty_users"]

def get_current_shift_name(now_utc=None):
    state=get_on_shift_state(now_utc)
    return ", ".join(s["name"] for s in state["active_shifts"]) if state["active_shifts"] else (
        "Off Hours" if state["has_configured_shifts"] else "No Shifts Configured")

async def ensure_indexes():
    if _native is not None:
        return # Native schema preparation owns indexes; never create schema in bot startup.
    from backend.storage.case_store import ensure_indexes as ensure
    await ensure()

def issue_code(data_dir,uid):
    if _native is not None:
        return _native.tokens.issue_code(uid)
    from backend.web_account_codes import issue_code as issue
    return issue(data_dir,uid)

def track_message(data_dir,chat_id,message_id):
    if _native is not None:
        return _native.tokens.track_message(chat_id,message_id)
    from backend.web_account_codes import track_message as track
    return track(data_dir,chat_id,message_id)

def due_messages(data_dir):
    if _native is not None:
        return _native.tokens.due_messages()
    from backend.web_account_codes import due_messages as due
    return due(data_dir)

def forget_message(data_dir,chat_id,message_id):
    if _native is not None:
        return _native.tokens.forget_message(chat_id,message_id)
    from backend.web_account_codes import forget_message as forget
    return forget(data_dir,chat_id,message_id)
