"""Compose all Parts Manual repositories from a single PostgreSQL schema.

No partial native/legacy mixing. Both the API and the external worker must use
the same schema ID, transaction provider and durable import queue.
"""
from dataclasses import dataclass
import re
from backend.infrastructure.postgres_parts_manual import PostgresPartsManual
from backend.infrastructure.postgres_parts_photos import PostgresPartsPhotos
from backend.infrastructure.postgres_parts_visuals import PostgresPartsVisuals
from backend.infrastructure.postgres_parts_import_jobs import PostgresPartsImportJobs

@dataclass(frozen=True)
class PartsRepositories:
    catalog: PostgresPartsManual
    photos: PostgresPartsPhotos
    visuals: PostgresPartsVisuals
    jobs: PostgresPartsImportJobs

    @classmethod
    def from_import(cls,pg,import_id):
        if not isinstance(import_id,str) or not re.fullmatch(r"[a-f0-9]{32}",import_id):
            raise ValueError("Verified native import ID required")
        catalog=PostgresPartsManual(pg,"kurtex_aux_"+import_id)
        photos=PostgresPartsPhotos(catalog)
        visuals=PostgresPartsVisuals(catalog,photos)
        jobs=PostgresPartsImportJobs(catalog,visuals)
        # Do not create missing tables or point at a different import.
        with catalog.read_conn() as conn:
            for table in ("parts_manual_items","parts_manual_photos","parts_visual_assets",
                          "parts_visual_gallery","parts_import_jobs","parts_manual_import_lock"):
                found=conn.execute("SELECT to_regclass(%s) AS relation",(catalog.schema+"."+table,)).fetchone()
                if not found or found["relation"] is None:
                    raise RuntimeError("Incomplete native Parts Manual schema")
        return cls(catalog,photos,visuals,jobs)

    def catalog_dependencies(self):
        from backend.storage import parts_intelligence_store
        return dict(catalog=self.catalog,photos=self.photos,visuals=self.visuals,intelligence=parts_intelligence_store)

    def intelligence_dependencies(self):
        """The shared stores of searches, evidence and suppliers use the database chosen for the request."""
        from backend.storage import parts_enrichment_jobs,parts_intelligence_store,parts_supplier_registry
        return dict(catalog=self.catalog,visuals=self.visuals,intelligence=parts_intelligence_store,
                    suppliers=parts_supplier_registry,jobs=parts_enrichment_jobs)

    def import_dependencies(self,smart_lists,fleet_sheets):
        expected="kurtex_sheets_"+self.catalog.schema.removeprefix("kurtex_aux_")
        # Both sheet repositories may wrap the schema as SQL identifiers; the
        # composition root is responsible for resolving their common import ID.
        if getattr(fleet_sheets,"schema",None)!=expected:
            raise ValueError("Fleet Sheets must belong to the same verified import")
        return dict(catalog=self.catalog,jobs=self.jobs,smart_lists=smart_lists,
                    fleet_sheets=fleet_sheets,visuals=self.visuals)
