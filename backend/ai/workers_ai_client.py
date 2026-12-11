"""Shared Workers AI transport, usable by API and independent workers."""
import json
import logging
import os
import urllib.request
import urllib.error

logger=logging.getLogger(__name__)

class WorkersAI:
    def __init__(self,account_id,token,model,fast_model):
        self.account_id=account_id
        self.token=token
        self.model=model
        self.fast_model=fast_model

    @classmethod
    def from_environment(cls):
        return cls(os.getenv("CLOUDFLARE_ACCOUNT_ID","").strip(),
                   os.getenv("CLOUDFLARE_API_TOKEN","").strip(),
                   os.getenv("KURTEX_AI_MODEL","@cf/meta/llama-4-scout-17b-16e-instruct").strip(),
                   os.getenv("KURTEX_AI_FAST_TEXT_MODEL","@cf/meta/llama-3.1-8b-instruct-fast").strip())

    def configured(self):
        return bool(self.account_id and self.token)

    def _cf_ai_prepare(self,messages, max_tokens=900, temperature=0.2, image_data_url=None, images=None, stream=False, model_override=None):
        if not self.account_id or not self.token:
            raise RuntimeError("Workers AI is not configured")
        image_inputs = images or ([image_data_url] if image_data_url else [])
        chosen_model = model_override or (self.model if image_inputs else (self.fast_model or self.model))
        url=f"https://api.cloudflare.com/client/v4/accounts/{self.account_id}/ai/run/{chosen_model}"
        payload_messages=[dict(m) for m in messages]
        payload_body={"messages":payload_messages,"max_tokens":max_tokens,"temperature":temperature}
        if stream:
            payload_body["stream"]=True
        if image_inputs:
            for i in range(len(payload_messages)-1,-1,-1):
                if payload_messages[i].get("role")=="user":
                    payload_messages[i]["content"]=[{"type":"text","text":str(payload_messages[i].get("content") or "")}] + [
                        {"type":"image_url","image_url":{"url":u}} for u in image_inputs[:12]]
                    break
        headers={"Authorization":f"Bearer {self.token}","Content-Type":"application/json"}
        if stream:
            headers["Accept"]="text/event-stream, application/json"
        return urllib.request.Request(url,data=json.dumps(payload_body).encode("utf-8"),method="POST",headers=headers)

    def _extract_cf_text(self,value):
        if value is None:return ""
        if isinstance(value,str):return value
        if isinstance(value,list):return "\n".join(filter(None,(self._extract_cf_text(x) for x in value)))
        if isinstance(value,dict):
            for key in ("response","content","text","generated_text","output_text"):
                if key in value:
                    found=self._extract_cf_text(value.get(key))
                    if found:return found
            if isinstance(value.get("choices"),list) and value["choices"]:
                found=self._extract_cf_text(value["choices"][0])
                if found:return found
            if value.get("message") is not None:
                found=self._extract_cf_text(value["message"])
                if found:return found
        return ""

    def _cf_ai(self,messages, max_tokens=900, temperature=0.2, image_data_url=None, images=None):
        image_inputs = images or ([image_data_url] if image_data_url else [])
        models_to_try = [self.model] if image_inputs or self.fast_model == self.model else [self.fast_model, self.model]
        last_err = None
        payload = None
        for idx, mdl in enumerate(models_to_try):
            req=self._cf_ai_prepare(messages,max_tokens,temperature,image_data_url,images,stream=False,model_override=mdl)
            try:
                with urllib.request.urlopen(req,timeout=18 if idx==0 and len(models_to_try)>1 else 35) as resp:
                    payload=json.loads(resp.read().decode("utf-8"))
                if isinstance(payload,dict) and payload.get("success") is False:
                    raise RuntimeError("Workers AI API returned an error")
                text=self._extract_cf_text((payload or {}).get("result") if isinstance(payload,dict) else payload)
                if text:
                    return text.strip()
            except Exception as e:
                last_err = e
                logger.warning("Workers AI model %s attempt failed: %s", mdl, type(e).__name__)
                continue
        if isinstance(last_err, RuntimeError):
            raise last_err
        raise RuntimeError("Workers AI request failed")

    def _cf_ai_stream(self,messages, max_tokens=900, temperature=0.2, image_data_url=None, images=None):
        """Yield incremental response chunks from Workers AI SSE, falling back to non-stream JSON."""
        image_inputs = images or ([image_data_url] if image_data_url else [])
        models_to_try = [self.model] if image_inputs or self.fast_model == self.model else [self.fast_model, self.model]
        resp = None
        for idx, mdl in enumerate(models_to_try):
            req=self._cf_ai_prepare(messages,max_tokens,temperature,image_data_url,images,stream=True,model_override=mdl)
            try:
                resp=urllib.request.urlopen(req,timeout=18 if idx==0 and len(models_to_try)>1 else 40)
                break
            except Exception as e:
                logger.warning("Workers AI stream model %s failed: %s", mdl, type(e).__name__)
                if idx == len(models_to_try) - 1:
                    if isinstance(e, urllib.error.HTTPError):
                        raise RuntimeError(f"Workers AI HTTP {getattr(e,'code','error')}")
                    raise RuntimeError("Workers AI request failed")
        with resp:
            ctype=str(resp.headers.get("Content-Type") or "").lower()
            if "text/event-stream" not in ctype:
                payload=json.loads(resp.read().decode("utf-8"))
                if isinstance(payload,dict) and payload.get("success") is False:
                    raise RuntimeError("Workers AI API returned an error")
                full=self._extract_cf_text((payload or {}).get("result") if isinstance(payload,dict) else payload)
                if not full:
                    raise RuntimeError("Workers AI returned no readable response")
                yield full.strip()
                return
            emitted=False
            for raw_line in resp:
                line=raw_line.decode("utf-8","replace").strip()
                if not line or line.startswith(":") or not line.startswith("data:"):
                    continue
                body=line[5:].strip()
                if body=="[DONE]":
                    break
                try:
                    chunk_obj=json.loads(body)
                except Exception:
                    continue
                delta=""
                if isinstance(chunk_obj,dict):
                    if isinstance(chunk_obj.get("response"),str):
                        delta=chunk_obj["response"]
                    elif isinstance(chunk_obj.get("choices"),list) and chunk_obj["choices"]:
                        c0=chunk_obj["choices"][0] or {}
                        delta=str(((c0.get("delta") or {}).get("content")) or ((c0.get("message") or {}).get("content")) or c0.get("text") or "")
                if delta:
                    emitted=True
                    yield delta
            if not emitted:
                raise RuntimeError("Workers AI returned empty stream")
