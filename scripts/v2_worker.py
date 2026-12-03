"""Run a dedicated RQ worker on a private staging queue. Never starts Telegram."""
from datetime import datetime, timezone
import hashlib
import os
from redis import Redis
from rq import Queue, Retry, Worker
from rq.exceptions import DuplicateJobError
from rq.registry import FailedJobRegistry, ScheduledJobRegistry, StartedJobRegistry
from rq.serializers import JSONSerializer

QUEUE="kurtex-v2-staging-files"

def connection(*, monitor=False):
    if os.getenv("RAILWAY_PROJECT_ID")!="b34e4565-81c2-4626-acd4-8437ef1dc77f" or os.getenv("RAILWAY_ENVIRONMENT_ID")!="2af7bf16-bac3-463f-a080-1fbd2148ee22":
        raise RuntimeError("Worker restricted to Kurtex Staging")
    url=os.environ["KURTEX_WORKER_REDIS_URL"]
    return Redis.from_url(url, socket_connect_timeout=3, socket_timeout=3 if monitor else None)

def queue_snapshot():
    with connection(monitor=True) as redis:
        queue = Queue(QUEUE, connection=redis, serializer=JSONSerializer)
        now = datetime.now(timezone.utc)
        workers = Worker.all(queue=queue, serializer=JSONSerializer)
        # Keep the status response aggregate-only. No job or worker identifiers
        # and no payload, result, or failure details are returned.
        ages = [max(0, int((now - worker.last_heartbeat).total_seconds()))
                for worker in workers if worker.last_heartbeat is not None]
        return {
            "queued": queue.count,
            "running": StartedJobRegistry(queue=queue).get_job_count(cleanup=False),
            "scheduled": ScheduledJobRegistry(queue=queue).get_job_count(cleanup=False),
            "failed": FailedJobRegistry(queue=queue).get_job_count(cleanup=False),
            "active_workers": sum(age <= 450 for age in ages),
            "last_heartbeat_age_seconds": min(ages, default=None),
        }


def enqueue_verification(key,size):
    from backend.storage.object_rehearsal import validate_key
    from backend.core.v2_jobs import verify_rehearsal_object
    validate_key(key)
    if type(size) is not int or size<0:
        raise ValueError("Invalid object size")
    queue = Queue(QUEUE, connection=connection(), serializer=JSONSerializer)
    job_id = "verify-" + hashlib.sha256(f"{key}:{size}".encode()).hexdigest()
    try:
        return queue.enqueue_call(
            verify_rehearsal_object,
            args=(key, size),
            description="Verify rehearsal object",
            job_id=job_id,
            unique=True,
            timeout=180,
            ttl=3600,
            result_ttl=300,
            failure_ttl=3600,
            retry=Retry(max=3, interval=[5, 30, 120]),
        ).id
    except DuplicateJobError:
        return job_id


if __name__=="__main__":
    from backend.storage.object_rehearsal import configuration
    configuration()
    redis=connection()
    Worker([Queue(QUEUE,connection=redis,serializer=JSONSerializer)],connection=redis,serializer=JSONSerializer).work(with_scheduler=True)
