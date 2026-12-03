"""Run a dedicated RQ worker on a private staging queue. Never starts Telegram."""
import os
from redis import Redis
from rq import Queue, Worker
from rq.serializers import JSONSerializer

QUEUE="kurtex-v2-staging-files"

def connection():
    if os.getenv("RAILWAY_PROJECT_ID")!="b34e4565-81c2-4626-acd4-8437ef1dc77f" or os.getenv("RAILWAY_ENVIRONMENT_ID")!="2af7bf16-bac3-463f-a080-1fbd2148ee22":
        raise RuntimeError("Worker restricted to Kurtex Staging")
    url=os.environ["KURTEX_WORKER_REDIS_URL"]
    return Redis.from_url(url,socket_connect_timeout=3)

def enqueue_verification(key,size):
    from backend.storage.object_rehearsal import validate_key
    from backend.core.v2_jobs import verify_rehearsal_object
    validate_key(key)
    if type(size) is not int or size<0:
        raise ValueError("Invalid object size")
    queue=Queue(QUEUE,connection=connection(),serializer=JSONSerializer)
    return queue.enqueue(verify_rehearsal_object,key,size,
                         job_timeout=180,ttl=3600,result_ttl=300,failure_ttl=3600).id

if __name__=="__main__":
    from backend.storage.object_rehearsal import configuration
    configuration()
    redis=connection()
    Worker([Queue(QUEUE,connection=redis,serializer=JSONSerializer)],connection=redis,serializer=JSONSerializer).work()
