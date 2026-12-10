"""Optional independent backup mirror. Never delete remote objects or modify live data.

AES-256-GCM envelope: magic, 12-byte nonce, ciphertext, 16-byte tag.
Object key is authenticated associated data. Key is provided separately, never
stored in SQLite, backup manifests or logs. The offsite job is not a startup gate.
"""
from contextlib import closing
from datetime import datetime, timedelta, timezone
import hashlib
import json
import os
from pathlib import Path
import re
import tempfile
import uuid

MAGIC=b"KRTXENC1"
CHUNK=1024*1024
ATTACHMENT_PATH=re.compile(r"[A-Za-z0-9_-]+/[A-Za-z0-9_-]+\.[A-Za-z0-9]+")
MAX_ATTACHMENT_BYTES=100*1024*1024

def key_from_env():
    raw=os.environ.get("KURTEX_OFFSITE_ENCRYPTION_KEY","")
    if not re.fullmatch(r"[0-9a-fA-F]{64}",raw):
        raise RuntimeError("A separately managed 32-byte offsite encryption key is required")
    return bytes.fromhex(raw)

def encrypt(source,target,key,object_key):
    from cryptography.hazmat.primitives.ciphers import Cipher,algorithms,modes
    nonce=os.urandom(12)
    enc=Cipher(algorithms.AES(key),modes.GCM(nonce)).encryptor()
    enc.authenticate_additional_data(MAGIC+object_key.encode("utf-8"))
    h=hashlib.sha256();size=0
    with source.open("rb") as src,target.open("wb") as out:
        out.write(MAGIC+nonce)
        for chunk in iter(lambda:src.read(CHUNK),b""):
            h.update(chunk);size+=len(chunk)
            out.write(enc.update(chunk))
        out.write(enc.finalize());out.write(enc.tag)
    return h.hexdigest(),size

def decrypt(source,target,key,object_key,expected_sha=None):
    """Authenticate and validate before publishing a new output; never overwrite."""
    from cryptography.hazmat.primitives.ciphers import Cipher,algorithms,modes
    if target.exists():
        raise FileExistsError("Refusing to overwrite recovery output")
    total=source.stat().st_size
    if total<len(MAGIC)+28:raise ValueError("Truncated encrypted backup")
    temp=target.with_name("."+target.name+"."+uuid.uuid4().hex+".tmp")
    try:
        with source.open("rb") as src:
            header=src.read(len(MAGIC)+12)
            if not header.startswith(MAGIC):raise ValueError("Invalid envelope")
            src.seek(-16,2);tag=src.read(16);src.seek(len(header))
            dec=Cipher(algorithms.AES(key),modes.GCM(header[len(MAGIC):],tag)).decryptor()
            dec.authenticate_additional_data(MAGIC+object_key.encode("utf-8"))
            remain=total-len(header)-16;h=hashlib.sha256()
            with temp.open("xb") as out:
                os.chmod(temp,0o600)
                while remain:
                    block=src.read(min(remain,CHUNK))
                    if not block:raise ValueError("Truncated ciphertext")
                    remain-=len(block);plain=dec.update(block);h.update(plain);out.write(plain)
                plain=dec.finalize();h.update(plain);out.write(plain)
            if expected_sha and h.hexdigest()!=expected_sha:
                raise ValueError("Plaintext checksum mismatch")
        # Atomic publication with no overwrite, even if another recovery starts concurrently.
        os.link(temp,target)
        return h.hexdigest()
    finally:
        temp.unlink(missing_ok=True)

def sha_file(path):
    h=hashlib.sha256()
    with path.open("rb") as stream:
        for chunk in iter(lambda:stream.read(CHUNK),b""):h.update(chunk)
    return h.hexdigest()

def put_encrypted(store,bucket,object_key,source,key,lock_days=0,expected_sha=None,expected_size=None):
    with tempfile.TemporaryDirectory(prefix="kurtex-offsite-") as tmp:
        encrypted=Path(tmp)/"backup.enc"
        sha,size=encrypt(source,encrypted,key,object_key)
        if expected_sha is not None and sha!=expected_sha:raise ValueError("Source checksum changed")
        if expected_size is not None and size!=expected_size:raise ValueError("Source size changed")
        cipher_sha=sha_file(encrypted);cipher_size=encrypted.stat().st_size
        args={"Bucket":bucket,"Key":object_key,"Metadata":{"sha256":cipher_sha},"ContentType":"application/octet-stream"}
        until=None
        if lock_days:
            until=datetime.now(timezone.utc)+timedelta(days=lock_days)
            args.update(ObjectLockMode="COMPLIANCE",ObjectLockRetainUntilDate=until)
        with encrypted.open("rb") as stream:store.put_object(**args,Body=stream)
        h=hashlib.sha256();count=0
        with closing(store.get_object(Bucket=bucket,Key=object_key)["Body"]) as body:
            for chunk in iter(lambda:body.read(CHUNK),b""):
                count+=len(chunk);h.update(chunk)
        if count!=cipher_size or h.hexdigest()!=cipher_sha:raise RuntimeError("Offsite ciphertext verification failed")
        if until:
            ret=store.get_object_retention(Bucket=bucket,Key=object_key)["Retention"]
            if ret.get("Mode")!="COMPLIANCE" or ret["RetainUntilDate"]<until-timedelta(seconds=2):
                raise RuntimeError("Offsite object retention could not be verified")
        return {"key":object_key,"sha256":sha,"size":size,"encrypted_sha256":cipher_sha,
                "retention_verified":bool(until)}

def mirror_database(prefix,source,bucket,destination,offsite_bucket,key,lock_days):
    from backend.storage.backup_ops import read_manifest, download
    manifest=read_manifest(source,bucket,prefix)
    records=[]
    with tempfile.TemporaryDirectory(prefix="kurtex-offsite-db-") as tmp:
        root=Path(tmp)
        for item in manifest["files"]:
            path=root/item["name"]
            download(source,bucket,item,path)
            records.append(put_encrypted(destination,offsite_bucket,"encrypted/"+item["key"]+".enc",path,key,lock_days,item["sha256"],item["size"]))
            path.unlink()
        doc=root/"manifest.json"
        doc.write_text(json.dumps({"format":"KRTXENC1","source":prefix,"created_at":manifest["created_at"],"files":records}))
        result=put_encrypted(destination,offsite_bucket,"encrypted/"+prefix+"manifest.json.enc",doc,key,lock_days)
    return {"prefix":prefix,"databases":len(records),"manifest":result["key"],"retention_verified":bool(lock_days)}

def attachment_batch(data_dir,store,bucket,key,lock_days,max_files=100,max_bytes=512*1024*1024):
    """Incremental archive of retained local originals. No delete or source rewrite.

    Uploaded originals that exist only in the attachment bucket are not covered
    by this local-file job; inventory comparison is a separate deployment step.
    """
    root=Path(data_dir)/"workspace_uploads"
    journal=Path(data_dir)/"offsite_attachment_index.json"
    try:state=json.loads(journal.read_text())
    except (OSError,ValueError):state={}
    copied=0;total=0;pending=0;skipped=0
    key_id=hashlib.sha256(key).hexdigest()[:16]
    for folder in sorted(root.iterdir()) if root.is_dir() else ():
        if not folder.is_dir() or folder.is_symlink():continue
        for path in sorted(folder.iterdir()):
            rel=folder.name+"/"+path.name
            if not ATTACHMENT_PATH.fullmatch(rel) or not path.is_file() or path.is_symlink():continue
            try:st=path.stat()
            except FileNotFoundError:continue
            signature=[st.st_size,st.st_mtime_ns,key_id]
            if st.st_size>MAX_ATTACHMENT_BYTES:
                skipped+=1;continue
            old=state.get(rel,{})
            if old.get("signature")==signature and old.get("retention_days")==lock_days:continue
            pending+=1
            if copied>=max_files or total+st.st_size>max_bytes:continue
            sha=sha_file(path)
            object_key="encrypted/attachments/"+rel+"/"+key_id+"-"+sha+".enc"
            result=put_encrypted(store,bucket,object_key,path,key,lock_days,sha,st.st_size)
            # Only record a file that was actually verified, not one altered during copying.
            after=path.stat()
            if [after.st_size,after.st_mtime_ns,key_id]!=signature:continue
            state[rel]={"signature":signature,"retention_days":lock_days,"object":result}
            temp=journal.with_name("."+journal.name+"."+uuid.uuid4().hex)
            temp.write_text(json.dumps(state))
            os.replace(temp,journal)
            copied+=1;total+=st.st_size;pending-=1
    return {"copied":copied,"bytes":total,"pending":pending,"oversized":skipped,"tracked":len(state),
            "scope":"retained local workspace originals only"}

def bucket_attachment_batch(data_dir,source,source_bucket,store,bucket,key,lock_days,max_files=100,max_bytes=512*1024*1024):
    """Archive original objects even if their local copy is missing. No source mutations."""
    journal=Path(data_dir)/"offsite_bucket_attachment_index.json"
    try:state=json.loads(journal.read_text())
    except (OSError,ValueError):state={}
    copied=total=pending=oversized=0
    base="workspace/v1/"
    key_id=hashlib.sha256(key).hexdigest()[:16]
    for page in source.get_paginator("list_objects_v2").paginate(Bucket=source_bucket,Prefix=base):
        for obj in page.get("Contents",[]):
            name=obj["Key"]
            if not name.startswith(base):continue
            rel=name[len(base):]
            if not ATTACHMENT_PATH.fullmatch(rel):continue
            size=int(obj["Size"])
            if size>MAX_ATTACHMENT_BYTES:oversized+=1;continue
            signature=[str(obj.get("ETag","")),size,str(obj.get("LastModified","")),key_id,lock_days]
            if state.get(name,{}).get("signature")==signature:continue
            pending+=1
            if copied>=max_files or total+size>max_bytes:continue
            args={"Bucket":source_bucket,"Key":name}
            if obj.get("ETag"):args["IfMatch"]=obj["ETag"]
            response=source.get_object(**args)
            with tempfile.TemporaryDirectory(prefix="kurtex-offsite-attachment-") as tmp:
                path=Path(tmp)/"original"
                h=hashlib.sha256();count=0
                with closing(response["Body"]) as body,path.open("wb") as output:
                    for chunk in iter(lambda:body.read(CHUNK),b""):
                        count+=len(chunk)
                        if count>size:raise ValueError("Attachment size changed")
                        h.update(chunk);output.write(chunk)
                sha=h.hexdigest()
                metadata_sha=response.get("Metadata",{}).get("sha256")
                if count!=size or (metadata_sha and metadata_sha!=sha):raise ValueError("Attachment source verification failed")
                object_key="encrypted/attachments/"+rel+"/"+key_id+"-"+sha+".enc"
                result=put_encrypted(store,bucket,object_key,path,key,lock_days,sha,size)
            state[name]={"signature":signature,"object":result}
            temp=journal.with_name("."+journal.name+"."+uuid.uuid4().hex)
            temp.write_text(json.dumps(state))
            os.replace(temp,journal)
            copied+=1;total+=size;pending-=1
    return {"copied":copied,"bytes":total,"pending":pending,"oversized":oversized,"tracked":len(state),
            "scope":"primary attachment bucket originals"}

def run(data_dir,prefix):
    from backup_start import offsite_target
    from backend.storage.backup_ops import client
    destination=offsite_target()
    if destination is None:return None
    key=key_from_env()
    lock_days=int(os.environ.get("KURTEX_OFFSITE_LOCK_DAYS","0"))
    if lock_days and not 30<=lock_days<=3650:raise ValueError("Invalid compliance retention period")
    source,bucket=client()
    store,target=destination
    result=mirror_database(prefix,source,bucket,store,target,key,lock_days)
    result["attachments"]=attachment_batch(data_dir,store,target,key,lock_days)
    from backend.storage import attachment_bucket
    if attachment_bucket.enabled():
        result["bucket_attachments"]=bucket_attachment_batch(data_dir,attachment_bucket.client(),attachment_bucket.bucket(),store,target,key,lock_days)
    return result

def persist_status(data_dir,result):
    path=Path(data_dir)/"offsite_status.json"
    temp=path.with_name("."+path.name+"."+uuid.uuid4().hex)
    temp.write_text(json.dumps(dict(result,at=datetime.now(timezone.utc).isoformat())))
    os.replace(temp,path)

if __name__=="__main__":
    import argparse
    parser=argparse.ArgumentParser(description="Decrypt a Kurtex offsite archive into a new local file.")
    parser.add_argument("operation",choices=["decrypt"])
    parser.add_argument("source",type=Path)
    parser.add_argument("target",type=Path)
    parser.add_argument("object_key")
    parser.add_argument("--sha256",default=None)
    args=parser.parse_args()
    print("Verified plaintext SHA-256:",decrypt(args.source,args.target,key_from_env(),args.object_key,args.sha256))
