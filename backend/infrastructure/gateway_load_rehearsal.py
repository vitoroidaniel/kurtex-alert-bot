"""Bounded CI-only sustained read and browser reload diagnostics."""
from concurrent.futures import ThreadPoolExecutor
import math
import threading
import time
import requests

def percentile(values,p):
    values=sorted(values)
    return round(values[max(0,math.ceil(len(values)*p)-1)],2)

def sustained_reads(origins,clients,cert,*,seconds,concurrency):
    if not 10<=seconds<=120 or not 1<=concurrency<=50:
        raise ValueError("Bounded rehearsal only")
    kinds=tuple(origins)
    barrier=threading.Barrier(concurrency,timeout=30)
    def virtual_client(index):
        kind=kinds[index%len(kinds)]
        samples=[]
        with requests.Session() as session:
            session.verify=cert
            session.cookies.set("session",clients[kind].cookies.get("session"))
            barrier.wait()
            end=time.monotonic()+seconds
            while time.monotonic()<end:
                started=time.perf_counter()
                response=session.get(origins[kind]+"/api/workspace/board",timeout=15,allow_redirects=False)
                assert response.status_code==200,(kind,response.status_code)
                data=response.json()
                assert any(case.get("full_id")=="cross-service-report" for case in data["cases"]),kind
                assert "no-store" in response.headers.get("Cache-Control","")
                samples.append((time.perf_counter()-started)*1000)
                time.sleep(max(0,1-(time.perf_counter()-started)))
        return kind,samples
    start=time.monotonic()
    with ThreadPoolExecutor(max_workers=concurrency) as pool:results=list(pool.map(virtual_client,range(concurrency)))
    values=[v for _,samples in results for v in samples]
    assert all(samples for _,samples in results)
    summary={"virtual_clients":concurrency,"duration_seconds":round(time.monotonic()-start,2),
             "requests":len(values),"errors":0,"p50_ms":percentile(values,.5),"p95_ms":percentile(values,.95),
             "p99_ms":percentile(values,.99),"max_ms":round(max(values),2),"by_gateway":{},
             "scope":"synthetic full board reads; independent HTTP clients reuse fixture account identities; not distinct human agents"}
    for kind in kinds:
        subset=[v for k,samples in results if k==kind for v in samples]
        if subset:summary["by_gateway"][kind]={"requests":len(subset),"p95_ms":percentile(subset,.95)}
    assert summary["p95_ms"]<2000,summary
    return summary

def browser_heap(context,page,origin):
    """Sample retained JS heap after five full reloads. Not proof of leak freedom."""
    cdp=context.new_cdp_session(page)
    def sample():
        cdp.send("HeapProfiler.collectGarbage")
        heap=cdp.send("Runtime.getHeapUsage")
        dom=cdp.send("Memory.getDOMCounters")
        return {"used_heap_bytes":heap["usedSize"],"documents":dom["documents"],"nodes":dom["nodes"],
                "listeners":dom["jsEventListeners"]}
    try:
        page.wait_for_timeout(400)
        first=sample()
        for _ in range(5):
            response=page.reload(wait_until="domcontentloaded",timeout=30000)
            assert response.status==200
            assert page.evaluate("async () => (await fetch('/api/workspace/board')).status")==200
            page.wait_for_timeout(200)
        last=sample()
        return {"first":first,"last":last,"heap_delta_bytes":last["used_heap_bytes"]-first["used_heap_bytes"],
                "reloads":5,"scope":"Chromium CDP post-GC samples; diagnostic, not a long-running leak certification"}
    finally:cdp.detach()
