"""ai media: cohesive Kurtex feature implementation.

Dependencies are explicitly injected at composition. No import of api.server.
"""
import base64
import csv
import io
import json
from pathlib import Path
from backend.ai.ai_video import process_video
from backend.ai.ai_video import transcribe_audio_with_metadata
from backend.ai.ai_video import MAX_VIDEO_BYTES


def register_ai_media(*,
    chat_storage,
):
    def _extract_ai_chat_file(f):
        name=Path(f.filename or "attachment").name
        ext=Path(name).suffix.lower()
        if ext in (".mp4",".mov",".webm"):
            raw=f.read(MAX_VIDEO_BYTES+1)
            parsed=process_video(raw,ext)
            parsed['blob']=chat_storage().put_blob(raw)
            audio=parsed.pop('_audio_bytes',None)
            if audio:parsed['audio_blob']=chat_storage().put_blob(audio)
            return name,parsed
        if ext in (".wav",".mp3",".m4a",".ogg",".aac"):
            raw=f.read(25_000_001)
            if len(raw)>25_000_000: raise ValueError("Audio must be under 25 MB")
            if not raw: raise ValueError("Audio is empty")
            result=transcribe_audio_with_metadata(raw)
            transcript=result['text']
            return name,{"kind":"audio","mime":f.mimetype or "audio/mpeg","transcript":transcript,"audio_status":"transcribed" if transcript else "no_speech","audio_language":result.get('language') or "","blob":chat_storage().put_blob(raw)}
        raw=f.read(5_000_001)
        if len(raw)>5_000_000: raise ValueError("File is too large (5 MB max)")
        if ext in (".jpg",".jpeg",".png",".webp"):
            if not raw: raise ValueError("Image is empty")
            from PIL import Image, ImageOps
            try:
                with Image.open(io.BytesIO(raw)) as image:
                    if image.width*image.height > 25_000_000:raise ValueError("Image exceeds 25 megapixels")
                    image=ImageOps.exif_transpose(image).convert("RGB")
                    image.thumbnail((1800,1800))
                    buffer=io.BytesIO();image.save(buffer,format="JPEG",quality=90)
                    raw=buffer.getvalue()
            except Exception as exc:raise ValueError("Unable to read image. Use a valid JPG, PNG or WEBP under 25 megapixels.") from exc
            ext=".jpg"
            mime={".jpg":"image/jpeg",".jpeg":"image/jpeg",".png":"image/png",".webp":"image/webp"}[ext]
            return name, {"kind":"image","mime":mime,"data":"data:"+mime+";base64,"+base64.b64encode(raw).decode("ascii")}
        if ext in (".txt",".md",".csv",".json"):
            try: text=raw.decode("utf-8")
            except UnicodeDecodeError: text=raw.decode("latin-1")
        elif ext==".pdf":
            from pypdf import PdfReader
            reader=PdfReader(io.BytesIO(raw)); text="\n".join((p.extract_text() or "") for p in reader.pages[:80])
        elif ext==".docx":
            from docx import Document
            doc=Document(io.BytesIO(raw)); text="\n".join(p.text for p in doc.paragraphs)
        elif ext==".xlsx":
            from openpyxl import load_workbook
            wb=load_workbook(io.BytesIO(raw),read_only=True,data_only=True)
            rows=[]
            for ws in wb.worksheets[:20]:
                rows.append("SHEET: "+ws.title)
                for row in ws.iter_rows(values_only=True):
                    vals=[str(v) for v in row if v is not None]
                    if vals: rows.append(" | ".join(vals))
                    if sum(len(x) for x in rows)>120000: break
            text="\n".join(rows)
        elif ext==".zip":
            import zipfile
            z=zipfile.ZipFile(io.BytesIO(raw))
            names=[x.filename for x in z.infolist() if not x.is_dir()][:500]
            snippets=[]
            for info in z.infolist()[:100]:
                if info.is_dir() or info.file_size>500000: continue
                if Path(info.filename).suffix.lower() in (".txt",".md",".csv",".json",".py",".js",".css",".html"):
                    try:
                        snippets.append("\nFILE: "+info.filename+"\n"+z.read(info).decode("utf-8","replace")[:12000])
                    except Exception: pass
            text="ZIP CONTENTS:\n"+"\n".join(names)+"\n"+"".join(snippets)
        else: raise ValueError("Supported files: MP4, MOV, WEBM, WAV, MP3, M4A, OGG, AAC, JPG, PNG, WEBP, PDF, DOCX, XLSX, ZIP, TXT, MD, CSV and JSON")
        text=text.strip()
        if not text: raise ValueError("No readable text was found in this file")
        mime={".pdf":"application/pdf",".docx":"application/vnd.openxmlformats-officedocument.wordprocessingml.document",
              ".xlsx":"application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",".zip":"application/zip",
              ".csv":"text/csv",".json":"application/json",".md":"text/markdown",".txt":"text/plain"}.get(ext,"application/octet-stream")
        return name, {"kind":"document","mime":mime,"content":text[:120000],"raw_b64":base64.b64encode(raw).decode("ascii")}

    return (
        _extract_ai_chat_file,
    )
