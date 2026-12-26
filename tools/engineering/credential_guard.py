"""High-confidence tracked-source credential scan. Never print matching values.

This is a lightweight release guard, not a complete secret scanner or history
audit. Files are read from the checked-out tracked tree only.
"""
import re
import subprocess
from pathlib import Path

RULES={
    "private-key":re.compile(rb"-----BEGIN (?:RSA |EC |DSA |OPENSSH |ENCRYPTED )?PRIVATE KEY-----\r?\n[A-Za-z0-9+/=]{32,}"),
    "github-token":re.compile(rb"\b(?:gh[pousr]_[A-Za-z0-9]{36,255}|github_pat_[A-Za-z0-9_]{50,255})\b"),
    "aws-access-key":re.compile(rb"\b(?:AKIA|ASIA)[A-Z0-9]{16}\b"),
    "telegram-bot-token":re.compile(rb"(?<![A-Za-z0-9_-])[0-9]{6,12}:[A-Za-z0-9_-]{35}(?![A-Za-z0-9_-])"),
    "slack-token":re.compile(rb"\bxox[baprs]-[A-Za-z0-9-]{20,}\b"),
}
SENSITIVE=re.compile(r"(?:^|/)(?:\.env(?:\..+)?|[^/]+\.(?:pem|key|p12|pfx|sqlite3|pickle)|credentials[^/]*\.json|secrets[^/]*\.json)$",re.I)
MAX_BYTES=16*1024*1024

def scan(root):
    paths=subprocess.check_output(["git","ls-files","-z"],cwd=root).split(b"\0")
    findings=[];scanned=0;unscanned=0
    for path in paths:
        if not path:continue
        name=path.decode("utf-8","surrogateescape")
        file=root/name
        if SENSITIVE.search(name) and not name.endswith((".env.example",".env.sample",".env.template")):
            findings.append(("sensitive-tracked-file",name))
        if file.is_symlink() or not file.is_file() or file.stat().st_size>MAX_BYTES:
            unscanned+=1;continue
        raw=file.read_bytes();scanned+=1
        for rule,pattern in RULES.items():
            if pattern.search(raw):findings.append((rule,name))
    return scanned,unscanned,findings

def main():
    root=Path(subprocess.check_output(["git","rev-parse","--show-toplevel"],text=True).strip())
    scanned,unscanned,findings=scan(root)
    for kind,name in findings:print("[SECURITY] "+kind+" in "+repr(name))
    print(f"[TRACKED SECRET SCAN] scanned={scanned} skipped={unscanned} findings={len(findings)}; values redacted")
    raise SystemExit(bool(findings))
if __name__=="__main__":main()
