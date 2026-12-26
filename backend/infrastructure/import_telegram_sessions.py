"""Import verified Telegram sessions during the final PostgreSQL migration."""
import argparse
import json
import os
import re

from backend.infrastructure.postgres import Postgres
from backend.infrastructure.postgres_telegram_sessions import PostgresTelegramSessions


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--snapshot", required=True, help="Legacy Telegram draft copy from the write-frozen backup")
    parser.add_argument("--sha256", required=True, help="SHA-256 from the verified backup inventory")
    args = parser.parse_args()
    if os.environ.get("KURTEX_RUNTIME") != "telegram-session-import":
        raise RuntimeError("Run in the explicit Telegram session migration role")
    import_id = os.environ["KURTEX_NATIVE_IMPORT_ID"]
    if not re.fullmatch(r"[a-f0-9]{32}", import_id):
        raise ValueError("The final import identifier is required")
    with Postgres(os.environ["KURTEX_DATABASE_URL"], private_only=True) as pg:
        with pg.transaction(read_only=True) as conn:
            target = conn.execute("SELECT current_database() AS name").fetchone()["name"]
            if target != "kurtex_live_" + import_id:
                raise RuntimeError("The session import target must be the final Kurtex database")
            row = conn.execute("SELECT report FROM public.kurtex_candidate_evidence WHERE id=1").fetchone()
            report = row["report"] if row else {}
            if not isinstance(report, dict) or (
                report.get("import_id") != import_id
                or report.get("write_frozen") is not True
                or report.get("exact_rows_verified") is not True
            ):
                raise RuntimeError("Verify the final write-frozen Kurtex import first")
        evidence = PostgresTelegramSessions(pg, "kurtex_aux_" + import_id).import_snapshot(args.snapshot, args.sha256)
    print(json.dumps(evidence, sort_keys=True), flush=True)


if __name__ == "__main__":
    main()
