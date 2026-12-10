"""Bounded worker execution for isolated durable queue validation.

A handler receives the same database transaction that fences its job completion.
Only transactional database effects are supported here. External side effects
need separate outbox/idempotency design and must not use this contract directly.
"""
from psycopg import sql


class TransactionalWorker:
    def __init__(self, queue, handlers, *, lease_seconds=60):
        if type(lease_seconds) is not int or not 1 <= lease_seconds <= 900:
            raise ValueError("Invalid worker lease")
        self.queue = queue
        self.handlers = dict(handlers)
        self.lease_seconds = lease_seconds

    def run_once(self):
        job = self.queue.claim(self.lease_seconds)
        if not job:
            return "idle"
        ident, token = job["id"], job["token"]
        handler = self.handlers.get(job["kind"])
        if handler is None:
            failed = self.queue.fail(ident, token, "unknown_job_kind")
            return "retry" if failed else "lease_lost"
        try:
            with self.queue.pg.transaction() as conn:
                row = conn.execute(sql.SQL(
                    "SELECT id FROM {} WHERE id=%s AND token=%s AND state='running' "
                    "AND lease_until>clock_timestamp() FOR UPDATE"
                ).format(self.queue.table), (ident, token)).fetchone()
                if not row:
                    return "lease_lost"
                # No network operations: the handler may only change this transaction.
                handler(conn, job)
                changed = conn.execute(sql.SQL(
                    "UPDATE {} SET state='done',token=NULL,lease_until=NULL,updated_at=now() "
                    "WHERE id=%s AND token=%s AND state='running' AND lease_until>clock_timestamp()"
                ).format(self.queue.table), (ident, token)).rowcount
                if changed != 1:
                    raise LeaseLost()
            return "done"
        except LeaseLost:
            return "lease_lost"
        except Exception:
            failed = self.queue.fail(ident, token, "handler_failed")
            return "retry" if failed else "lease_lost"


class LeaseLost(RuntimeError):
    pass
