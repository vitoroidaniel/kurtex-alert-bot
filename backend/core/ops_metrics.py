"""Bounded, process-local telemetry. No request bodies, SQL text or user identifiers."""
from collections import deque, defaultdict
from datetime import datetime, timezone
from pathlib import Path
import json
import os
import threading
import time
import shutil
import math

_lock=threading.Lock()
_events=deque(maxlen=20000)
_db=deque(maxlen=10000)
_started=time.monotonic()

def request_sample(endpoint,status,elapsed):
    with _lock:
        _events.append((time.monotonic(),str(endpoint or "unmatched")[:120],int(status),max(0,float(elapsed))))

def db_sample(kind,elapsed,locked=False):
    with _lock:
        _db.append((time.monotonic(),kind,max(0,float(elapsed)),bool(locked)))

def summary(values):
    if not values:return {"count":0,"mean_ms":None,"p95_ms":None}
    v=sorted(values)
    return {"count":len(v),"mean_ms":round(sum(v)/len(v)*1000,1),"p95_ms":round(v[math.ceil(.95*len(v))-1]*1000,1)}

def read_int(path):
    try:return int(Path(path).read_text().strip())
    except (OSError,ValueError):return None

def resources(data_dir):
    result={"disk":{},"memory_current_bytes":read_int("/sys/fs/cgroup/memory.current"),
            "memory_limit_bytes":read_int("/sys/fs/cgroup/memory.max"),"cpu_usage_usec":None,"cpu_percent":None}
    try:
        raw=dict(line.split() for line in Path("/sys/fs/cgroup/cpu.stat").read_text().splitlines())
        result["cpu_usage_usec"]=int(raw["usage_usec"])
        result["cpu_monotonic_seconds"]=time.monotonic()
    except (OSError,ValueError,KeyError):pass
    if data_dir is None:return result
    try:
        d=shutil.disk_usage(data_dir)
        result["disk"]={"total_bytes":d.total,"free_bytes":d.free,"used_percent":round(100*d.used/d.total,1)}
    except OSError:pass
    return result

def collect(data_dir=None):
    """Without a data directory nothing is said about a disk."""
    cutoff=time.monotonic()-900
    with _lock:
        events=[e for e in _events if e[0]>=cutoff]; db=[e for e in _db if e[0]>=cutoff]
    groups=defaultdict(list)
    for _,name,status,elapsed in events:groups[name].append((status,elapsed))
    endpoints=[]
    for name,items in groups.items():
        endpoints.append(dict(summary([x[1] for x in items]),endpoint=name,errors=sum(x[0]>=500 for x in items)))
    endpoints.sort(key=lambda x:x["p95_ms"] or 0,reverse=True)
    return {"scope":"current API worker; rolling 15 minutes; bounded samples","worker_pid":os.getpid(),
            "uptime_seconds":int(time.monotonic()-_started),"captured_at":datetime.now(timezone.utc).isoformat(),
            "api":dict(summary([e[3] for e in events]),errors=sum(e[2]>=500 for e in events),client_errors=sum(400<=e[2]<500 for e in events)),
            "endpoints":endpoints[:30],"sqlite":{"reads":summary([e[2] for e in db if e[1]=="read"]),"writes":summary([e[2] for e in db if e[1]=="write"]),"writer_wait":summary([e[2] for e in db if e[1]=="wait"]),"lock_errors":sum(e[3] for e in db)},
            "resources":resources(data_dir)}

def release_record(data_dir,stage,details=None):
    """Atomic latest release state; bounded history with no environment secrets."""
    path=Path(data_dir)/"release_health.json"
    try: previous=json.loads(path.read_text())
    except (OSError,ValueError):previous={}
    entry={"stage":stage,"at":datetime.now(timezone.utc).isoformat(),"commit":os.getenv("RAILWAY_GIT_COMMIT_SHA",""),
           "deployment":os.getenv("RAILWAY_DEPLOYMENT_ID",""),"details":details or {}}
    entries=(previous.get("events",[])+[entry])[-100:]
    tmp=path.with_suffix(".tmp")
    tmp.write_text(json.dumps({"latest":entry,"events":entries}))
    os.replace(tmp,path)

def release_status(data_dir):
    try:return json.loads((Path(data_dir)/"release_health.json").read_text())
    except (OSError,ValueError):return {"events":[]}
