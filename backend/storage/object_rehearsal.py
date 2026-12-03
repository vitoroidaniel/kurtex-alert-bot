"""Private S3 rehearsal storage. No live reads, redirects or deletes."""
import hashlib
import os
import re
from pathlib import Path
from urllib.parse import urlsplit

CHUNK=256*1024
KEY_RE=re.compile(r"rehearsal/v1/[0-9a-f]{64}/[0-9a-f]{64}\Z")
VARS=("ENDPOINT","BUCKET","REGION","ACCESS_KEY_ID","SECRET_ACCESS_KEY")

def configuration():
    values={key:os.environ.get("KURTEX_OBJECT_"+key,"") for key in VARS}
    if not all(values.values()) or urlsplit(values["ENDPOINT"]).scheme!="https":
        raise RuntimeError("Private HTTPS object storage configuration required")
    return values

def client():
    import boto3
    from botocore.config import Config
    conf=configuration()
    return boto3.client("s3",endpoint_url=conf["ENDPOINT"],region_name=conf["REGION"],
        aws_access_key_id=conf["ACCESS_KEY_ID"],aws_secret_access_key=conf["SECRET_ACCESS_KEY"],
        config=Config(signature_version="s3v4",s3={"addressing_style":os.getenv("KURTEX_OBJECT_STYLE","virtual")},
                      connect_timeout=5,read_timeout=30,retries={"max_attempts":2})),conf["BUCKET"]

def fingerprint(stream):
    digest=hashlib.sha256()
    count=0
    while True:
        data=stream.read(CHUNK)
        if not data:
            return digest.hexdigest(),count
        digest.update(data)
        count+=len(data)

def validate_key(key):
    if not isinstance(key,str) or not KEY_RE.fullmatch(key):
        raise ValueError("Invalid rehearsal object key")
    return key

def verify_object(key, expected_size=None):
    key=validate_key(key)
    s3,bucket=client()
    response=s3.get_object(Bucket=bucket,Key=key)
    body=response["Body"]
    expected_hash = key.rsplit("/", 1)[-1]
    try:
        if response.get("Metadata", {}).get("sha256") != expected_hash:
            raise RuntimeError("Object checksum metadata mismatch")
        sha,size=fingerprint(body)
    finally:
        body.close()
    if (sha != expected_hash or response.get("ContentLength") != size
            or (expected_size is not None and size != expected_size)):
        raise RuntimeError("Object integrity mismatch")
    return {"sha256":sha,"size":size}

def copy_file(path, relative_name):
    """Content-addressed keys; repeat runs cannot replace a different file version."""
    path=Path(path)
    s3,bucket=client()
    with path.open("rb") as source:
        sha,size=fingerprint(source)
        key="rehearsal/v1/"+hashlib.sha256(relative_name.encode()).hexdigest()+"/"+sha
        source.seek(0)
        s3.upload_fileobj(source,bucket,key,ExtraArgs={"ContentType":"application/octet-stream",
                          "Metadata":{"sha256":sha}})
    verified=verify_object(key,size)
    return {"key":key,**verified}
