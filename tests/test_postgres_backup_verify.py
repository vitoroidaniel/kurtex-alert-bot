import os
from pathlib import Path
import shutil
import tempfile
import unittest
from uuid import uuid4

from psycopg import connect, sql
from psycopg.conninfo import conninfo_to_dict, make_conninfo

from scripts.postgres_backup_verify import create, restore


class PostgresBackupVerifyTests(unittest.TestCase):
    @unittest.skipUnless(os.environ.get("KURTEX_TEST_POSTGRES_URL"), "Requires isolated PostgreSQL")
    def test_archive_restore_and_refusal_to_overwrite(self):
        self.assertTrue(shutil.which("pg_dump"))
        self.assertTrue(shutil.which("pg_restore"))
        options = conninfo_to_dict(os.environ["KURTEX_TEST_POSTGRES_URL"])
        self.assertEqual(options.get("dbname"), "kurtex_test")
        self.assertIn(options.get("host"), ("localhost", "127.0.0.1", "::1"))
        self.assertNotIn("service", options)
        self.assertIn(options.get("hostaddr"), (None, "127.0.0.1", "::1"))
        options.setdefault("hostaddr", "::1" if options["host"] == "::1" else "127.0.0.1")
        maintenance_dsn = make_conninfo(**options)
        suffix = uuid4().hex
        src_name = "kurtex_backup_" + suffix
        dst_name = "kurtex_restore_" + suffix
        with connect(maintenance_dsn, autocommit=True) as admin:
            for database in (src_name, dst_name):
                admin.execute(sql.SQL("CREATE DATABASE {}").format(sql.Identifier(database)))
                self.addCleanup(self.drop_database, maintenance_dsn, database)
        source = make_conninfo(maintenance_dsn, dbname=src_name)
        destination = make_conninfo(maintenance_dsn, dbname=dst_name)
        with connect(source) as conn:
            conn.execute("CREATE TABLE recoverable_case (unit text, amount numeric(12,2))")
            conn.execute("INSERT INTO recoverable_case VALUES ('Тест', 125.42), ('Тест', 125.42)")
        with tempfile.TemporaryDirectory() as tmp:
            bundle = Path(tmp) / "private"
            self.assertEqual(create(source, bundle), {"tables": 1, "rows": 2})
            self.assertEqual(restore(bundle, destination), {"verified": True, "tables": 1, "rows": 2})
            with self.assertRaisesRegex(RuntimeError, "not empty"):
                restore(bundle, destination)
            with (bundle / "database.dump").open("ab") as stream:
                stream.write(b"corruption")
            with self.assertRaisesRegex(RuntimeError, "trusted manifest"):
                restore(bundle, destination)

    @staticmethod
    def drop_database(dsn, name):
        with connect(dsn, autocommit=True) as conn:
            conn.execute(sql.SQL("DROP DATABASE {}").format(sql.Identifier(name)))
