"""Bounded video frame sampling and multilingual speech transcription.

A video is represented to the vision model by eight timestamped still frames.
Speech is transcribed separately; acoustic diagnosis and unsampled moments are
not claimed. This module never modifies Telegram case/media workflows.
"""
import base64
import io
import zipfile
import json
import os
from pathlib import Path
import re
import subprocess
import tempfile
from threading import BoundedSemaphore
import urllib.request

VIDEO_SLOTS=BoundedSemaphore(2)
MAX_VIDEO_BYTES=80*1024*1024
SAMPLED_FRAMES=8


def transcribe_audio_with_metadata(raw):
    """Cloudflare Whisper multilingual auto-detection; returns reported language if supplied.

    No forced English setting: the speech model detects Russian, Romanian,
    English, Spanish and other supported languages. A missing provider language
    is kept blank rather than guessed.
    """
    account=os.getenv('CLOUDFLARE_ACCOUNT_ID','').strip()
    token=os.getenv('CLOUDFLARE_API_TOKEN','').strip()
    if not account or not token:raise RuntimeError('Speech transcription is not configured')
    model=os.getenv('KURTEX_SPEECH_MODEL','@cf/openai/whisper-large-v3-turbo')
    url=f'https://api.cloudflare.com/client/v4/accounts/{account}/ai/run/{model}'
    body={'audio':base64.b64encode(raw).decode('ascii'),'task':'transcribe','vad_filter':True}
    request=urllib.request.Request(url,data=json.dumps(body).encode(),headers={
        'Authorization':'Bearer '+token,'Content-Type':'application/json'},method='POST')
    with urllib.request.urlopen(request,timeout=45) as response:payload=json.load(response)
    if not payload.get('success',True):raise RuntimeError('Speech provider rejected the request')
    result=payload.get('result') or {}
    if isinstance(result,str):result={'text':result}
    if not isinstance(result,dict):result={}
    lang=result.get('language') or result.get('detected_language') or ''
    if isinstance(lang,dict):lang=lang.get('code') or lang.get('language') or ''
    return {'text':str(result.get('text') or '').strip()[:16000], 'language':str(lang or '')[:30]}


def transcribe_audio(raw):
    """Legacy API: keep returning a string for existing callers."""
    return transcribe_audio_with_metadata(raw)['text']


def process_video(raw, suffix, transcriber=None):
    if not raw or len(raw)>MAX_VIDEO_BYTES:raise ValueError('Video must be under 80 MB')
    if not VIDEO_SLOTS.acquire(blocking=False):raise ValueError('Video processing is busy. Try again shortly.')
    try:
        import imageio_ffmpeg
        ffmpeg=imageio_ffmpeg.get_ffmpeg_exe()
        with tempfile.TemporaryDirectory(prefix='kurtex-video-') as folder:
            folder=Path(folder);source=folder/('input'+suffix);source.write_bytes(raw)
            common=[ffmpeg,'-nostdin','-hide_banner','-threads','1','-protocol_whitelist','file,pipe','-format_whitelist','mov,matroska,webm']
            probe=subprocess.run(common+['-i',str(source)],capture_output=True,timeout=15)
            metadata=probe.stderr.decode('utf-8','replace')
            match=re.search(r'Duration:\s*(\d+):(\d+):(\d+(?:\.\d+)?)',metadata)
            if not match or 'Video:' not in metadata:raise ValueError('Video cannot be decoded. Try MP4/H.264.')
            hours,minutes,seconds=map(float,match.groups());duration=hours*3600+minutes*60+seconds
            if not 0<duration<=120:raise ValueError('Use a video up to 2 minutes.')
            frames=[]
            # Eight samples across the clip, not continuous video understanding.
            for i in range(SAMPLED_FRAMES):
                timestamp=round(duration*(i+.5)/SAMPLED_FRAMES,3);target=folder/f'frame-{i}.jpg'
                command=common+['-ss',str(timestamp),'-i',str(source),'-an','-frames:v','1','-vf',
                    'scale=1280:1280:force_original_aspect_ratio=decrease','-q:v','3','-y',str(target)]
                result=subprocess.run(command,capture_output=True,timeout=12)
                if result.returncode or not target.exists():raise ValueError('Unable to sample this video. Try MP4/H.264.')
                frames.append({'kind':'image','mime':'image/jpeg','name':f'Video frame {timestamp:.2f}s',
                    'timestamp':timestamp,'data':'data:image/jpeg;base64,'+base64.b64encode(target.read_bytes()).decode()})
            audio_status='no_audio';transcript='';warning='';audio_bytes=None;audio_language=''
            if 'Audio:' in metadata:
                wav=folder/'speech.wav'
                result=subprocess.run(common+['-i',str(source),'-vn','-t','120','-ac','1','-ar','16000','-y',str(wav)],capture_output=True,timeout=25)
                if result.returncode or not wav.exists():
                    audio_status='failed';warning='Audio extraction failed. Video frames are ready; add the driver explanation as text.'
                else:
                    audio_bytes=wav.read_bytes()
                    try:
                        result=(transcriber or transcribe_audio_with_metadata)(audio_bytes)
                        if isinstance(result,dict):
                            transcript=str(result.get('text') or '').strip()[:16000]
                            audio_language=str(result.get('language') or '')[:30]
                        else:transcript=str(result or '').strip()[:16000]
                        audio_status='transcribed' if transcript else 'no_speech'
                    except Exception:
                        audio_status='failed';warning='Speech transcription failed. Video frames are ready; retry or type the driver explanation.'
            return {'kind':'video','mime':{'.mov':'video/quicktime','.webm':'video/webm'}.get(suffix,'video/mp4'),
                'duration':duration,'frames':frames,'frames_sampled':len(frames),'frame_timestamps':[f['timestamp'] for f in frames],
                'visual_status':'frames_ready','_audio_bytes':audio_bytes,'transcript':transcript,
                'audio_status':audio_status,'audio_language':audio_language,'warning':warning}
    except (subprocess.TimeoutExpired,FileNotFoundError) as exc:
        raise ValueError('Video processing timed out or decoder is unavailable. Try a shorter MP4.') from exc
    finally:VIDEO_SLOTS.release()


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
            remaining=120000
            try:
                for ws in wb.worksheets[:20]:
                    if remaining <= 0:
                        break
                    label = "SHEET: "+ws.title
                    rows.append(label[:remaining])
                    remaining -= len(label)+1
                    for row in ws.iter_rows(max_row=20000, max_col=256, values_only=True):
                        if remaining <= 0:
                            break
                        vals=[str(v) for v in row if v is not None]
                        if vals:
                            line=" | ".join(vals)[:remaining]
                            rows.append(line)
                            remaining -= len(line)+1
            finally:
                wb.close()
            text="\n".join(rows)
        elif ext==".zip":
            with zipfile.ZipFile(io.BytesIO(raw)) as z:
                infos=z.infolist()
                names=[x.filename for x in infos if not x.is_dir()][:500]
                prefix="ZIP CONTENTS:\n"+"\n".join(names)+"\n"
                snippets=[]
                remaining=max(0,120000-len(prefix))
                for info in infos[:100]:
                    if remaining <= 0:
                        break
                    if info.is_dir() or info.file_size>500000:
                        continue
                    if Path(info.filename).suffix.lower() in (".txt",".md",".csv",".json",".py",".js",".css",".html"):
                        try:
                            with z.open(info) as member:
                                chunk=member.read(min(48000, remaining*4))
                            snippet=("\nFILE: "+info.filename+"\n"+chunk.decode("utf-8","replace")[:12000])[:remaining]
                            snippets.append(snippet)
                            remaining-=len(snippet)
                        except (OSError, RuntimeError, zipfile.BadZipFile):
                            continue
                text=prefix+"".join(snippets)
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
