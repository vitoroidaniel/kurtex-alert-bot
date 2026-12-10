"""One commit-ordered event cursor and revision watermark for native case writers.

PostgreSQL sequences alone do not guarantee commit order: a later sequence
value can become visible before an earlier transaction commits. Serialize
allocation through the shared cases_version row so clients cannot skip events.
Call after acquiring the case row lock, and commit in the same transaction.
"""
from psycopg import sql


def next_case_event(conn,meta,sequence):
    conn.execute(sql.SQL("INSERT INTO {} AS current_meta (key,value) VALUES('cases_version','1') "
                         "ON CONFLICT(key) DO UPDATE SET value=(current_meta.value::bigint+1)::text")
                 .format(meta))
    return conn.execute("SELECT nextval(%s::regclass) AS id",
                        (sequence.as_string(conn),)).fetchone()["id"]
