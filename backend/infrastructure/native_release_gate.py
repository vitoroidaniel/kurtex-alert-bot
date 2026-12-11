"""Fail-closed production activation; this module never manufactures acceptance evidence."""
import re
from psycopg import sql

CHECKS = ("application_ready", "write_frozen", "exact_rows_verified", "financial_cents_match",
          "external_attachments_verified", "api_contracts_verified", "client_integration_verified",
          "backup_restore_verified", "post_cutover_recovery_verified", "runtime_providers_verified", "mobile_push_imported")

def verify_release(pg, import_id, manifest, release_sha):
    for value,size in ((import_id,32),(manifest,64),(release_sha,40)):
        if not isinstance(value,str) or not re.fullmatch("[a-f0-9]{%d}" % size,value):
            raise ValueError("Exact import, manifest and release identities required.")
    with pg.transaction(read_only=True) as conn:
        name=conn.execute("SELECT current_database() AS name").fetchone()["name"]
        if name!="kurtex_live_"+import_id:
            raise RuntimeError("Production API requires the reconciled live database, not a rehearsal.")
        # Release evidence is written only by a separate migration administrator.
        # Reject ownership, inherited mutation privileges and schema creation.
        access=conn.execute("""SELECT has_table_privilege(current_user,'public.kurtex_candidate_evidence','INSERT,UPDATE,DELETE,TRUNCATE,TRIGGER') OR
            has_schema_privilege(current_user,'public','CREATE') OR has_database_privilege(current_user,current_database(),'CREATE') OR EXISTS (
                SELECT 1 FROM pg_roles WHERE rolname=current_user AND (rolsuper OR rolcreaterole OR rolcreatedb OR rolbypassrls)
            ) AS unsafe""").fetchone()
        if not access or access["unsafe"]:raise RuntimeError("Runtime role can modify protected release evidence or create database objects.")
        row=conn.execute("SELECT report FROM public.kurtex_candidate_evidence WHERE id=1").fetchone()
        report=row["report"] if row else None
        if not isinstance(report,dict) or report.get("database")!=name or report.get("import_id")!=import_id or report.get("manifest_sha256")!=manifest or report.get("release_sha")!=release_sha:
            raise RuntimeError("Production API release evidence does not match.")
        if any(report.get(k) is not True for k in CHECKS):
            raise RuntimeError("Production API acceptance evidence is incomplete.")
        if conn.execute("SHOW default_transaction_read_only").fetchone()["default_transaction_read_only"]!="off":
            raise RuntimeError("Production database is not writable.")
        for domain in ("domain","core","security","aux","sheets","ai"):
            schema="kurtex_"+domain+"_"+import_id
            if not conn.execute("SELECT 1 FROM pg_namespace WHERE nspname=%s",(schema,)).fetchone():
                raise RuntimeError("Missing reconciled domain: "+domain)
        push_sha=report.get("mobile_push_snapshot_sha256")
        if not isinstance(push_sha,str) or not re.fullmatch(r"[a-f0-9]{64}",push_sha):
            raise RuntimeError("Verified mobile push snapshot identity missing.")
        push_schema="kurtex_push_"+import_id
        push=conn.execute(sql.SQL("SELECT source_sha256,manifest_sha256,report FROM {} WHERE id=1").format(sql.Identifier(push_schema,"import_receipt"))).fetchone()
        push_access=conn.execute("SELECT has_table_privilege(current_user,%s,'INSERT,UPDATE,DELETE,TRUNCATE,TRIGGER') AS unsafe",(push_schema+".import_receipt",)).fetchone()
        if not push_access or push_access["unsafe"]:raise RuntimeError("Runtime role can modify protected mobile import receipt.")
        if not push or push["source_sha256"]!=push_sha or push["manifest_sha256"]!=manifest or push["report"].get("exact_rows_verified") is not True or push["report"].get("source_unchanged") is not True:
            raise RuntimeError("Mobile push import receipt does not match final release evidence.")
        writes=report.get("verified_api_writes")
        if not isinstance(writes,list) or not writes or any(not isinstance(pair,list) or len(pair)!=2 or pair[0] not in ("POST","PUT","PATCH","DELETE") or not isinstance(pair[1],str) for pair in writes):
            raise RuntimeError("Verified write contract inventory missing.")
        return frozenset(tuple(pair) for pair in writes)

def verify_route_contracts(app, allowed):
    from backend.infrastructure.api_route_inventory import inventory
    result=inventory(app)
    if result["missing"] or result["dynamic_declarations_skipped"]:
        raise RuntimeError("Native HTTP route inventory is incomplete.")
    actual=frozenset((method,rule.endpoint) for rule in app.url_map.iter_rules() for method in rule.methods if method in ("POST","PUT","PATCH","DELETE"))
    if actual!=allowed:
        raise RuntimeError("Production write contracts differ from verified release evidence.")
    return result
