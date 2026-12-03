"""Build an opt-in search index on an OFFLINE SQLite rehearsal copy."""
import argparse
from contextlib import closing
from pathlib import Path
import sqlite3
from backend.storage.case_fts import install

if __name__ == "__main__":
    p=argparse.ArgumentParser(description=__doc__)
    p.add_argument("backup")
    a=p.parse_args()
    path=Path(a.backup).resolve(strict=True)
    if path.name=="kurtex.sqlite3" or Path("/app/data") in path.parents:
        p.error("Use a distinctly named offline rehearsal copy outside live storage.")
    with closing(sqlite3.connect(path.as_uri()+"?mode=rw",uri=True)) as conn:
        conn.execute("BEGIN IMMEDIATE")
        try:
            count=install(conn)
            conn.commit()
        except BaseException:
            conn.rollback()
            raise
    print("Indexed rows:",count)
