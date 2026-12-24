"""Coordinate all known snapshot imports; never activate application storage."""
import argparse
import re
import json
from pathlib import Path
import uuid

from psycopg import sql
from backend.infrastructure import case_domain_migration as cases
from backend.infrastructure import core_domain_migration as core
from backend.infrastructure import sheets_migration as sheets
from backend.infrastructure import ai_domain_migration as ai
from backend.infrastructure import security_domain_migration as security
from backend.infrastructure import auxiliary_domain_migration as auxiliary
from backend.infrastructure.postgres import Postgres
from backend.infrastructure.validation_probe import settings
from backend.storage.migration_inventory import inventory


def preflight(report):
    expected = {"kurtex.sqlite3", "kurtex-smart-lists.sqlite3", security.SOURCE, *ai.SOURCES, *auxiliary.SOURCES}
    actual = {d["name"] for d in report["databases"]}
    if core.SCHEDULE_SOURCE in actual:expected.add(core.SCHEDULE_SOURCE)
    # These are complete pre-upgrade recovery copies. transfer() archives
    # them under distinct source names. Only kurtex.sqlite3 feeds live cases.
    for db in report["databases"]:
        if re.fullmatch(r"\.before-unit-tags-[a-z0-9_]{8}\.sqlite3", db["name"]):
            tables = {t["name"] for t in db["tables"] if t["kind"] == "table"}
            if not {"cases", "meta", "users"} <= tables:
                raise ValueError("Invalid unit upgrade recovery copy")
            expected.add(db["name"])
    if len(actual) != len(report["databases"]):
        raise ValueError("Duplicate snapshot database")
    if actual != expected:
        raise ValueError("Snapshot coverage mismatch; missing=" +
                         ",".join(sorted(expected - actual)) + "; unmapped=" +
                         ",".join(sorted(actual - expected)))
    if report["foreign_key_violations"]:
        raise ValueError("Source contains foreign key violations")
    if not report["manifest_verified"]:
        raise ValueError("Verified snapshot manifest required")


def rehearse(pg, directory, manifest, media_dir):
    """Return aggregate evidence only; clean up successful temporary imports."""
    before = inventory(directory, manifest)
    preflight(before)
    case_rows = cases.source_rows(directory, manifest)
    core_rows = core.load(directory, manifest)
    suffix = uuid.uuid4().hex
    names = {key: "kurtex_" + prefix + "_" + suffix for key, prefix in
             (("cases", "domain"), ("core", "core"), ("sheets", "sheets"), ("ai", "ai"), ("security", "security"), ("auxiliary", "aux"))}
    completed = []
    reports = {}
    try:
        for key, operation in (
            ("cases", lambda: cases.copy_and_verify(pg, case_rows, names["cases"])),
            ("core", lambda: core.copy_and_verify(pg, core_rows, names["core"])),
            ("sheets", lambda: sheets.copy_and_verify(pg, directory, manifest, names["sheets"])),
            ("ai", lambda: ai.migrate(pg, directory, manifest, media_dir, names["ai"])),
            ("security", lambda: security.migrate(pg, directory, manifest, names["security"])),
            ("auxiliary", lambda: auxiliary.migrate(pg, directory, manifest, names["auxiliary"])),
        ):
            reports[key] = operation()
            completed.append(key)
            if not reports[key].get("exact_rows_verified"):
                raise RuntimeError("Missing reconciliation evidence: " + key)
        after = inventory(directory, manifest)
        if before != after:
            raise RuntimeError("Source snapshot inventory changed")
        return {"scope": "isolated shadow import only",
                "database_count": before["database_count"],
                "source_unchanged": True,
                "domains": reports,
                "production_ready": False,
                "external_attachments_verified": False,
                "application_write_parity_verified": False}
    finally:
        for key in reversed(completed):
            with pg.transaction() as conn:
                conn.execute(sql.SQL("DROP SCHEMA {} CASCADE").format(sql.Identifier(names[key])))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("directory", type=Path)
    parser.add_argument("--manifest", type=Path, required=True)
    parser.add_argument("--media-dir", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    url, _, private = settings()
    # Exclusive output; never overwrite a source file or an earlier report.
    with args.output.open("x", encoding="utf-8") as output:
        with Postgres(url, private_only=private) as pg:
            result = rehearse(pg, args.directory, args.manifest, args.media_dir)
        json.dump(result, output, indent=2, sort_keys=True)
        output.write("\n")


if __name__ == "__main__":
    main()
