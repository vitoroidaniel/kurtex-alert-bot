"""Reviewed lessons on PostgreSQL. The rules and the SQL are those of LearningStore."""
from contextlib import contextmanager
import re

from backend.ai.ai_learning import LearningStore
from backend.infrastructure.postgres_store_connection import StoreConnection


class PostgresLearningStore(LearningStore):
    def __init__(self,pg,schema):
        if not re.fullmatch(r"kurtex_ai_[a-f0-9]{32}",schema):
            raise ValueError("Only isolated AI schemas are supported")
        self.pg=pg
        self.schema=schema

    @contextmanager
    def connect(self):
        with self.pg.transaction() as db:
            # One writer at a time, as in SQLite: a review and a new rating must not cross.
            db.execute("SELECT pg_advisory_xact_lock(hashtextextended(%s,0))",(self.schema+":LearningStore",))
            yield StoreConnection.within(db,self.schema)
