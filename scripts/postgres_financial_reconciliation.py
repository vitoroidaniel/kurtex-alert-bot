"""Read-only SQL reconciliation for the V2 PostgreSQL rehearsal projection.

This is a projection total, NOT the canonical Repair Spend report. It is
intended to check SQL sums and date grouping against the rehearsal manifest.
"""
import argparse
from datetime import date
import json
import os
import re
from psycopg import connect,sql

def summarize(dsn,schema,start,end):
    if not re.fullmatch(r"kurtex_rehearsal_[a-z0-9_]{1,36}",schema):
        raise ValueError("Rehearsal schema required")
    start,end=date.fromisoformat(start),date.fromisoformat(end)
    if start>=end:
        raise ValueError("Invalid date range")
    with connect(dsn,connect_timeout=10) as conn:
        conn.execute("SET TRANSACTION READ ONLY")
        conn.execute("SET LOCAL statement_timeout = '15s'")
        table=sql.Identifier(schema,"v2_case_summary")
        rows=conn.execute(sql.SQL("""SELECT report_day, count(*), count(amount_cents),
                     coalesce(sum(amount_cents),0), max(amount_cents)
                     FROM {} WHERE report_day >= %s AND report_day < %s
                     AND NOT simulated AND NOT testing
                     GROUP BY report_day ORDER BY report_day""").format(table),(start,end)).fetchall()
    return [{"day":r[0].isoformat(),"cases":r[1],"priced":r[2],"cents":int(r[3]),"max_cents":r[4]} for r in rows]

if __name__=="__main__":
    p=argparse.ArgumentParser(description=__doc__)
    p.add_argument("--schema",required=True)
    p.add_argument("--start",required=True)
    p.add_argument("--end",required=True)
    a=p.parse_args()
    try:
        print(json.dumps(summarize(os.environ["KURTEX_REHEARSAL_DATABASE_URL"],a.schema,a.start,a.end)))
    except Exception as exc:
        print(json.dumps({"ok":False,"error_type":type(exc).__name__}))
        raise SystemExit(1) from None
