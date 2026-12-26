"""Read repository retains exact/prefix lookup, agent counts and board visibility."""
import json
from datetime import datetime, timezone
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from backend.storage import db
from backend.storage.sqlite_case_queries import SQLiteCaseQueries

class SQLiteCaseQueriesTests(unittest.TestCase):
    def test_reads(self):
        with TemporaryDirectory() as temp:
            root=Path(temp)
            now=datetime(2026,12,10,tzinfo=timezone.utc)
            queries=SQLiteCaseQueries(lambda:root,today_str=lambda:"2026-12-10",
                 utc_now=lambda:now,chicago_date_str=lambda value:str(value or "")[:10],
                 parse_timestamp=datetime.fromisoformat,week_start_str=lambda:"2026-12-07",
                 is_maintenance_report=lambda case:case["status"]=="reported")
            with db.write_tx(root) as c:
                for ident,status,hidden in [("qa-1","assigned",False),("qa-2","reported",False),("qa-3","reported",True)]:
                    case={"id":ident,"status":status,"agent_id":101,"opened_at":now.isoformat(),
                          "reported_at":now.isoformat(),"board_hidden":hidden}
                    c.execute("INSERT INTO cases(id,status,agent_id,opened_at,reported_at,data_json) VALUES(?,?,?,?,?,?)",
                              (ident,status,101,now.isoformat(),now.isoformat(),json.dumps(case)))
            self.assertEqual(queries.get_case("qa-1")["status"],"assigned")
            self.assertEqual(queries.get_case_or_prefix("qa-"),(None,True))
            self.assertEqual(queries.get_case_or_prefix("missing"),(None,False))
            self.assertEqual(queries.count_active_cases_for_agent(101)["total"],1)
            self.assertEqual(queries.get_agent_cases_page_data(101)[-1][0]["id"],"qa-1")
            self.assertEqual([x["id"] for x in queries.get_workspace_board_cases()],["qa-2"])
            self.assertEqual(len(queries.get_all_cases()),3)

if __name__=="__main__":
    unittest.main()
