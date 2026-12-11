"""Reject unsafe or excessive Office archives before handing them to parsers."""
import io
from pathlib import PurePosixPath
import zipfile

MAX_ENTRIES=1500
MAX_EXPANDED=48*1024*1024
MAX_MEMBER=16*1024*1024

def validate_office_archive(raw,extension):
    expected={".docx":"word/document.xml",".xlsx":"xl/workbook.xml"}.get(extension)
    if expected is None:raise ValueError("Unsupported Office archive")
    with zipfile.ZipFile(io.BytesIO(raw)) as archive:
        seen=validate_zip_members(archive)
        if "[Content_Types].xml" not in seen or expected not in seen:raise ValueError("Invalid Office document")


def validate_zip_members(archive):
    entries=archive.infolist()
    if len(entries)>MAX_ENTRIES:raise ValueError("Too many archive members")
    total=0;seen=set()
    for member in entries:
        name=member.filename
        path=PurePosixPath(name)
        if not name or path.is_absolute() or ".." in path.parts or "\\" in name or name in seen or ":" in name:
            raise ValueError("Unsafe archive member")
        seen.add(name);total+=member.file_size
        if member.flag_bits&1 or member.compress_type not in (zipfile.ZIP_STORED,zipfile.ZIP_DEFLATED):
            raise ValueError("Unsupported archive compression")
        if total>MAX_EXPANDED or member.file_size>MAX_MEMBER:
            raise ValueError("Expanded Office archive exceeds limit")
        if name.casefold().endswith("vbaproject.bin"):raise ValueError("Macro archive unsupported")
    return seen
