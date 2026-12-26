"""Bound expensive authenticated operations per identity, across API workers.

Normal case reads, ordinary edits and presence heartbeats are not throttled here.
Use the existing atomic PostgreSQL rate-limit repository; fail closed if it fails.
"""
from flask import jsonify

# (maximum attempts, window seconds). Shared categories prevent endpoint hopping.
POLICIES={
    "ai_generation":(30,60),
    "part_search":(24,60),
    "knowledge_import":(12,60),
    "attachment_upload":(60,60),
    "realtime_ticket":(30,60),
    "realtime_stream":(30,60),
}
def category(endpoint,method):
    if endpoint in ("api_ai_chat","api_ai_followups","api_ai_test","api_ai_related_cases","api_ai_knowledge_tags","api_dashboard_support_insights","api_report_ai_draft") and method=="POST":return "ai_generation"
    if endpoint in ("api_parts_native_search","api_parts_native_image","api_parts_manual_ai_enrich","api_parts_manual_refresh_ai","api_parts_manual_maintenance_refresh","api_parts_enrichment_jobs","api_parts_reference_photos"):return "part_search"
    if endpoint in ("api_ai_knowledge_upload","api_ai_knowledge_reindex","api_ai_native_fleet_csv") and method=="POST":return "knowledge_import"
    if endpoint.startswith("api_native_attachment_") and method=="POST":return "attachment_upload"
    if endpoint=="api_native_workspace_realtime_ticket":return "realtime_ticket"
    if endpoint=="api_native_workspace_stream":return "realtime_stream"
    return None

def check_request_limit(security,uid,endpoint,method):
    name=category(endpoint,method)
    if name is None:return None
    maximum,window=POLICIES[name]
    try:accepted=security.attempt("native-request:"+name+":"+str(uid),limit=maximum,seconds=window)
    except Exception:return jsonify(error="Request protection temporarily unavailable."),503
    if not accepted:
        response=jsonify(error="Too many requests. Retry shortly.",code="rate_limited")
        response.status_code=429
        response.headers["Retry-After"]=str(window)
        return response
    return None
