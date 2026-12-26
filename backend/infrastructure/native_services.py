"""Central composition root for the native Kurtex application.

All repositories share one verified import identifier and one transaction
provider. Construction checks schema presence, without creating records.
The current caller is the isolated native rehearsal; production activation
requires the full release gate and a persistent reconciled import.
"""
from dataclasses import dataclass
from contextlib import contextmanager
import re

from backend.infrastructure.postgres_case_reader import PostgresCaseReader
from backend.infrastructure.postgres_workspace import (
    PostgresWorkspace, is_maintenance_report, workspace_can_edit, workspace_revision,
)
from backend.infrastructure.postgres_case_lifecycle import PostgresCaseLifecycle
from backend.infrastructure.postgres_case_attachments import PostgresCaseAttachments
from backend.infrastructure.postgres_case_expenses import PostgresCaseExpenses
from backend.infrastructure.postgres_board_preferences import PostgresBoardPreferences
from backend.infrastructure.postgres_board_configuration import PostgresBoardConfiguration
from backend.infrastructure.postgres_roster import PostgresRoster
from backend.infrastructure.postgres_active_alerts import PostgresActiveAlerts
from backend.infrastructure.postgres_permissions import PostgresPermissions, PostgresSecurityAudit
from backend.infrastructure.postgres_auth_state import PostgresAuthState
from backend.infrastructure.postgres_web_security import PostgresWebSecurity
from backend.infrastructure.postgres_documents import PostgresDocuments
from backend.infrastructure.native_document_state import NativeDocumentState,SettingsDocument
from backend.infrastructure.postgres_smart_lists import PostgresSmartLists
from backend.infrastructure.postgres_fleet_sheets import PostgresFleetSheets
from backend.infrastructure.parts_repositories import PartsRepositories
from backend.infrastructure.postgres_chat_store import PostgresChatStore
from backend.infrastructure.postgres_learning import PostgresLearningStore
from backend.infrastructure.postgres_fleet_knowledge import PostgresFleetKnowledgeStore
from backend.infrastructure.postgres_knowledge_index import PostgresKnowledgeIndex


class ReadOnlyTransactions:
    """Rehearsal API must not mutate data even through a misclassified GET."""
    def __init__(self,pg):
        self._pg=pg

    @contextmanager
    def transaction(self,read_only=False):
        with self._pg.transaction(read_only=True) as conn:
            yield conn


@dataclass(frozen=True)
class NativeServices:
    import_id: str
    cases: PostgresCaseReader
    workspace: PostgresWorkspace
    lifecycle: PostgresCaseLifecycle
    attachments: PostgresCaseAttachments
    expenses: PostgresCaseExpenses
    accounts: PostgresBoardPreferences
    board_configuration: PostgresBoardConfiguration
    roster: PostgresRoster
    alerts: PostgresActiveAlerts
    permissions: PostgresPermissions
    audit: PostgresSecurityAudit
    tokens: PostgresAuthState
    security: PostgresWebSecurity
    documents: PostgresDocuments
    smart_lists: PostgresSmartLists
    fleet_sheets: PostgresFleetSheets
    parts: PartsRepositories
    chats: PostgresChatStore
    learning: PostgresLearningStore
    fleet_knowledge: PostgresFleetKnowledgeStore
    knowledge_index: PostgresKnowledgeIndex

    def document(self,key,kind):
        return NativeDocumentState(self.documents,key,kind)

    def ai_settings(self):
        return SettingsDocument(self.documents,"ai-settings",dict)

    def issue_summaries(self):
        return SettingsDocument(self.documents,"issue-summaries",dict)

    @classmethod
    def from_rehearsal(cls,pg,import_id,*,media,permission_defaults,pages,presence=None):
        if not isinstance(import_id,str) or not re.fullmatch(r"[a-f0-9]{32}",import_id):
            raise ValueError("Verified native import ID required")
        if not callable(getattr(media,"read_blob",None)) or not callable(getattr(media,"put_blob",None)):
            raise ValueError("Explicit AI media backend required")
        with pg.transaction(read_only=True) as conn:
            name=conn.execute("SELECT current_database() AS name").fetchone()["name"]
            if not re.fullmatch(r"kurtex_rehearsal_[a-f0-9]{32}",name):
                raise RuntimeError("Application composition is currently restricted to isolated rehearsal databases")
            for domain in ("domain","core","security","aux","sheets","ai"):
                schema="kurtex_"+domain+"_"+import_id
                if not conn.execute("SELECT 1 FROM pg_namespace WHERE nspname=%s",(schema,)).fetchone():
                    raise RuntimeError("Missing reconciled domain: "+domain)
        return cls._compose(ReadOnlyTransactions(pg),import_id,media,permission_defaults,pages,presence)

    @classmethod
    def from_final_import(cls,pg,import_id,*,media,permission_defaults,pages,ci=False):
        """Read-only route composition inside the newly imported, unrouted target.
        Never grants the production write gate and never accepts a preview URL.
        """
        import os
        if os.getenv("KURTEX_RUNTIME")!="final-import" or os.getenv("KURTEX_MAINTENANCE_MODE")!="on":
            raise RuntimeError("Dedicated frozen importer required")
        if not isinstance(import_id,str) or not re.fullmatch(r"[a-f0-9]{32}",import_id):
            raise ValueError("Exact import identifier required")
        if ci and os.getenv("GITHUB_ACTIONS")!="true":raise RuntimeError("CI only")
        expected=("kurtex_cutover_test_" if ci else "kurtex_live_")+import_id
        with pg.transaction(read_only=True) as conn:
            if conn.execute("SELECT current_database() AS name").fetchone()["name"]!=expected:
                raise RuntimeError("Final import target identity mismatch")
            if conn.execute("SELECT to_regclass('public.kurtex_candidate_evidence') AS evidence").fetchone()["evidence"] is not None:
                raise RuntimeError("Final import composition only before receipt creation")
            for domain in ("domain","core","security","aux","sheets","ai"):
                if not conn.execute("SELECT 1 FROM pg_namespace WHERE nspname=%s",("kurtex_"+domain+"_"+import_id,)).fetchone():
                    raise RuntimeError("Missing reconciled domain: "+domain)
        return cls._compose(ReadOnlyTransactions(pg),import_id,media,permission_defaults,pages,None)

    @classmethod
    def from_validation(cls,pg,import_id,*,media,permission_defaults,pages,presence=None):
        """Writable composition only on the explicitly isolated validation database."""
        from backend.infrastructure.validation_probe import settings
        from urllib.parse import urlsplit
        url,_,_=settings()
        if not isinstance(import_id,str) or not re.fullmatch(r"[a-f0-9]{32}",import_id):
            raise ValueError("Verified synthetic import required")
        if not callable(getattr(media,"read_blob",None)) or not callable(getattr(media,"put_blob",None)):
            raise ValueError("Explicit media backend required")
        if getattr(getattr(pg,"pool",None),"conninfo",None)!=url:
            raise RuntimeError("Connection must match isolated validation configuration")
        with pg.transaction(read_only=True) as conn:
            name=conn.execute("SELECT current_database() AS name").fetchone()["name"]
            if name.startswith(("kurtex_live_","kurtex_rehearsal_")) or name!=urlsplit(url).path.lstrip("/"):
                raise RuntimeError("Writable composition is not permitted on a retained or live database")
            for domain in ("domain","core","security","aux","sheets","ai"):
                schema="kurtex_"+domain+"_"+import_id
                if not conn.execute("SELECT 1 FROM pg_namespace WHERE nspname=%s",(schema,)).fetchone():
                    raise RuntimeError("Missing validation domain: "+domain)
        return cls._compose(pg,import_id,media,permission_defaults,pages,presence)

    @classmethod
    def _compose(cls,pg,import_id,media,permission_defaults,pages,presence):
        domain,core,security,aux,sheets,ai=("kurtex_"+x+"_"+import_id for x in ("domain","core","security","aux","sheets","ai"))
        return cls(
            import_id=import_id,
            cases=PostgresCaseReader(pg,domain),
            workspace=PostgresWorkspace(pg,domain,core),
            lifecycle=PostgresCaseLifecycle(pg,domain,core,is_maintenance_report=is_maintenance_report),
            attachments=PostgresCaseAttachments(pg,domain,core,is_maintenance_report=is_maintenance_report),
            expenses=PostgresCaseExpenses(pg,domain,can_edit=workspace_can_edit,revision=workspace_revision),
            accounts=PostgresBoardPreferences(pg,core),
            board_configuration=PostgresBoardConfiguration(pg,domain,core),
            roster=PostgresRoster(pg,core),
            alerts=PostgresActiveAlerts(pg,import_id),
            permissions=PostgresPermissions(pg,core,permission_defaults,pages),
            audit=PostgresSecurityAudit(pg,core),
            tokens=PostgresAuthState(pg,aux),
            security=PostgresWebSecurity(pg,security),
            documents=PostgresDocuments(pg,core),
            smart_lists=PostgresSmartLists(pg,sheets),
            fleet_sheets=PostgresFleetSheets(pg,sheets,presence=presence),
            parts=PartsRepositories.from_import(pg,import_id),
            chats=PostgresChatStore(pg,ai,media),
            learning=PostgresLearningStore(pg,ai),
            fleet_knowledge=PostgresFleetKnowledgeStore(pg,ai),
            knowledge_index=PostgresKnowledgeIndex(pg,ai),
        )
