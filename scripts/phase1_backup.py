"""Phase 1: inventory, snapshot and verify an OFFLINE copy of Kurtex data.

Run on separately exported, quiesced data directories, never the live mounts.
The private manifest contains file names; console output contains counts only.
A verified bundle is not evidence of an actual disaster-recovery exercise.
"""
import argparse
import hashlib
import json
import os
from pathlib import Path
import shutil
import sqlite3
import tarfile
import tempfile
import uuid

from scripts.backup_sqlite import snapshot
from scripts.v2_restore_verify import report
from backend.storage.object_rehearsal import fingerprint, client

MANIFEST = "manifest.json"
VERSION = 1
MOUNTS = (Path("/app/data"), Path("/data"))


def offline_root(value):
    root = Path(value).resolve(strict=True)
    if not root.is_dir() or root == Path(root.anchor):
        raise ValueError("Supply an exported data directory")
    if any(root == mount or mount in root.parents or root in mount.parents for mount in MOUNTS):
        raise ValueError("Live mounts and their ancestors are forbidden")
    return root


def files(root):
    result = {}
    for path in sorted(root.rglob("*")):
        if path.is_symlink() or getattr(path, "is_junction", lambda: False)():
            raise ValueError("Linked files or directories are forbidden")
        if path.is_dir():
            continue
        if not path.is_file():
            raise ValueError("Only ordinary files are supported")
        result[path.relative_to(root).as_posix()] = path
    return result


def kind(path):
    with path.open("rb") as stream:
        if stream.read(16) == b"SQLite format 3\x00":
            return "sqlite"
    if path.suffix.lower() in (".db", ".sqlite", ".sqlite3"):
        raise ValueError("Invalid or empty database file")
    return "json" if path.suffix.lower() == ".json" else "file"


def inventory(root):
    paths = files(root)
    databases = {name for name, path in paths.items()
                 if kind(path) == "sqlite"}
    sidecars = {name for name in paths
                if any(name == db + suffix for db in databases
                       for suffix in ("-wal", "-shm", "-journal"))}
    # Orphan sidecars may contain recoverable data; do not silently discard them.
    if any(name.endswith(("-wal", "-shm", "-journal")) and name not in sidecars
           for name in paths):
        raise ValueError("Unpaired SQLite sidecar")
    return {name: (path, kind(path)) for name, path in paths.items()
            if name not in sidecars}


def digest(path):
    with path.open("rb") as stream:
        sha, size = fingerprint(stream)
    return {"sha256": sha, "bytes": size}


def logical(path):
    info = report(path)
    return {"counts": info["counts"], "row_fingerprints": info["row_fingerprints"]}


def summary(entries):
    counts = {"sqlite": 0, "json": 0, "file": 0}
    for item in entries.values():
        counts[item["kind"]] += 1
    return {"counts": counts, "bytes": sum(x["bytes"] for x in entries.values())}


def verify(bundle):
    bundle = offline_root(bundle)
    manifest = bundle / MANIFEST
    if manifest.is_symlink() or not manifest.is_file():
        raise ValueError("Missing complete manifest")
    data = json.loads(manifest.read_text(encoding="utf-8"))
    if data.get("version") != VERSION or not isinstance(data.get("entries"), dict):
        raise ValueError("Unsupported manifest")
    entries = data["entries"]
    if not entries:
        raise ValueError("Empty backup")
    actual = files(bundle)
    if set(actual) != {MANIFEST} | {"data/" + name for name in entries}:
        raise RuntimeError("Missing or unexpected bundle files")
    # Never construct filesystem paths from untrusted manifest names.
    for name, path in actual.items():
        if name == MANIFEST:
            continue
        expected = entries[name.removeprefix("data/")]
        if digest(path) != {key: expected[key] for key in ("sha256", "bytes")}:
            raise RuntimeError("File checksum mismatch")
        if kind(path) != expected["kind"]:
            raise RuntimeError("File type mismatch")
        if expected["kind"] == "sqlite" and logical(path) != expected["logical"]:
            raise RuntimeError("SQLite reconciliation mismatch")
    return {"verified": True, **summary(entries)}


def create(source, destination):
    source = offline_root(source)
    destination = Path(destination).resolve()
    if destination.exists() or destination == source or source in destination.parents or destination in source.parents:
        raise ValueError("Destination must be a new, separate directory")
    if any(destination == mount or mount in destination.parents for mount in MOUNTS):
        raise ValueError("Destination must not be a live mount")
    source_entries = inventory(source)
    if not source_entries:
        raise ValueError("Cannot create an empty backup")
    destination.mkdir(mode=0o700, parents=False, exist_ok=False)
    entries = {}
    try:
        for name, (path, category) in source_entries.items():
            target = destination / "data" / name
            target.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
            if category == "sqlite":
                before = logical(path)
                snapshot(path, target)
                after = logical(target)
                if before != after or logical(path) != before:
                    raise RuntimeError("SQLite contents changed or snapshot mismatch")
                extra = {"logical": after}
            else:
                before = digest(path)
                shutil.copyfile(path, target)
                if before != digest(target) or before != digest(path):
                    raise RuntimeError("File changed while copying")
                extra = {}
            target.chmod(0o600)
            entries[name] = {"kind": category, **digest(target), **extra}
        if set(inventory(source)) != set(source_entries):
            raise RuntimeError("Source inventory changed during backup")
        manifest = destination / MANIFEST
        with manifest.open("x", encoding="utf-8") as stream:
            manifest.chmod(0o600)
            json.dump({"version": VERSION, "entries": entries}, stream, sort_keys=True)
        return verify(destination)
    except BaseException:
        # An incomplete backup must never have a complete manifest.
        (destination / MANIFEST).unlink(missing_ok=True)
        raise


def upload(bundle):
    """Store a verified bundle under a unique private backup prefix; read back bytes."""
    bundle = offline_root(bundle)
    result = verify(bundle)
    with tempfile.TemporaryDirectory(prefix="kurtex-backup-") as temp:
        archive = Path(temp) / "bundle.tar.gz"
        with tarfile.open(archive, "x:gz") as tar:
            for name, path in files(bundle).items():
                tar.add(path, arcname=name, recursive=False)
        archive.chmod(0o600)
        expected = digest(archive)
        key = "backups/phase1/" + uuid.uuid4().hex + "/" + expected["sha256"] + ".tar.gz"
        s3, bucket = client()
        with archive.open("rb") as stream:
            s3.upload_fileobj(stream, bucket, key,
                              ExtraArgs={"ContentType": "application/gzip"})
        body = s3.get_object(Bucket=bucket, Key=key)["Body"]
        try:
            sha, size = fingerprint(body)
        finally:
            body.close()
        if {"sha256": sha, "bytes": size} != expected:
            raise RuntimeError("Remote archive checksum mismatch")
    return {**result, "remote_verified": True, "object_key": key, "archive": expected}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    inv = commands.add_parser("inventory")
    inv.add_argument("source")
    new = commands.add_parser("create")
    new.add_argument("source")
    new.add_argument("destination")
    new.add_argument("--offline", action="store_true", required=True,
                     help="Confirm source is a quiesced offline export")
    check = commands.add_parser("verify")
    check.add_argument("bundle")
    remote = commands.add_parser("upload")
    remote.add_argument("bundle")
    args = parser.parse_args()
    try:
        if args.command == "inventory":
            entries = inventory(offline_root(args.source))
            output = summary({name: {"kind": category, "bytes": path.stat().st_size}
                              for name, (path, category) in entries.items()})
        elif args.command == "create":
            output = create(args.source, args.destination)
        elif args.command == "verify":
            output = verify(args.bundle)
        else:
            output = upload(args.bundle)
        print(json.dumps(output, indent=2))
    except Exception as exc:
        print(json.dumps({"verified": False, "error_type": type(exc).__name__}))
        raise SystemExit(1) from None


if __name__ == "__main__":
    main()
