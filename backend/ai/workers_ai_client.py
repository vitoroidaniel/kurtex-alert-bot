"""Shared Workers AI transport, usable by API and independent workers."""
import json
import logging
import os
import time
import urllib.request
import urllib.error

logger=logging.getLogger(__name__)

class WorkersAI:
    def __init__(self,account_id,token,model,fast_model,chat_model="",language_model=""):
        self.account_id=account_id
        self.token=token
        self.model=model
        self.fast_model=fast_model
        self.chat_model=chat_model
        self.language_model=language_model

    @classmethod
    def from_environment(cls):
        return cls(os.getenv("CLOUDFLARE_ACCOUNT_ID","").strip(),
                   os.getenv("CLOUDFLARE_API_TOKEN","").strip(),
                   os.getenv("KURTEX_AI_MODEL","@cf/meta/llama-4-scout-17b-16e-instruct").strip(),
                   os.getenv("KURTEX_AI_FAST_TEXT_MODEL","@cf/meta/llama-3.1-8b-instruct-fast").strip(),
                   os.getenv("KURTEX_AI_CHAT_MODEL","@cf/openai/gpt-oss-120b").strip(),
                   os.getenv("KURTEX_AI_LANGUAGE_MODEL","@cf/google/gemma-4-26b-a4b-it").strip())

    def models(self, image_inputs, strong):
        """Which models to try, in order. strong: a person reads the answer, so the best writer goes first; "other" = not in English."""
        if image_inputs:
            order = [self.model, self.language_model]  # both can see
        elif strong:
            order = ([self.language_model] if strong == "other" else []) + [self.chat_model, self.model, self.fast_model]
        else:
            order = [self.fast_model, self.model]
        return [name for name in dict.fromkeys(order) if name]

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
        if "gpt-oss" in chosen_model:
            # This model thinks first, and its thinking counts toward the limit.
            payload_body["max_tokens"]=max_tokens+1600
            payload_body["reasoning_effort"]="low"
        elif "gemma-4" in chosen_model:
            payload_body["max_completion_tokens"]=payload_body.pop("max_tokens")+400
            payload_body["chat_template_kwargs"]={"enable_thinking":False}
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

    def _cf_ai(self,messages, max_tokens=900, temperature=0.2, image_data_url=None, images=None, strong=False):
        image_inputs = images or ([image_data_url] if image_data_url else [])
        models_to_try = self.models(image_inputs, strong)
        last_err = None
        payload = None
        for idx, mdl in enumerate(models_to_try):
            req=self._cf_ai_prepare(messages,max_tokens,temperature,image_data_url,images,stream=False,model_override=mdl)
            try:
                with urllib.request.urlopen(req,timeout=(20 if image_inputs else 30 if strong else 18) if idx==0 and len(models_to_try)>1 else 35) as resp:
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

    def _cf_ai_stream(self,messages, max_tokens=900, temperature=0.2, image_data_url=None, images=None, strong=False):
        """Yield the answer piece by piece. The next model takes over when one fails before it wrote anything."""
        image_inputs = images or ([image_data_url] if image_data_url else [])
        models = self.models(image_inputs, strong)
        for idx, mdl in enumerate(models):
            last = idx == len(models) - 1
            emitted = False
            try:
                req = self._cf_ai_prepare(messages, max_tokens, temperature, image_data_url, images, stream=True, model_override=mdl)
                with urllib.request.urlopen(req, timeout=40 if last else 12) as resp:
                    for delta in self._cf_stream_text(resp, None if last else time.monotonic() + 12):
                        emitted = True
                        yield delta
                if emitted:
                    return
                raise RuntimeError("Workers AI returned empty stream")
            except Exception as e:
                logger.warning("Workers AI stream model %s failed: %s", mdl, type(e).__name__)
                if emitted or last:
                    if isinstance(e, urllib.error.HTTPError):
                        raise RuntimeError(f"Workers AI HTTP {getattr(e,'code','error')}")
                    raise RuntimeError("Workers AI request failed")

    def _cf_stream_text(self,resp, start_by=None):
        """The text pieces of a Workers AI reply, streamed or plain JSON. start_by: give up when no text has come by then."""
        if "text/event-stream" not in str(resp.headers.get("Content-Type") or "").lower():
            payload = json.loads(resp.read().decode("utf-8"))
            if isinstance(payload, dict) and payload.get("success") is False:
                raise RuntimeError("Workers AI API returned an error")
            full = self._extract_cf_text((payload or {}).get("result") if isinstance(payload, dict) else payload)
            if full:
                yield full.strip()
            return
        for raw_line in resp:
            if start_by and time.monotonic() > start_by:
                raise TimeoutError("no text yet, the model is still thinking")
            line = raw_line.decode("utf-8", "replace").strip()
            if not line.startswith("data:"):
                continue
            body = line[5:].strip()
            if body == "[DONE]":
                return
            try:
                chunk = json.loads(body)
            except Exception:
                continue
            delta = ""
            if isinstance(chunk, dict):
                if isinstance(chunk.get("response"), str):
                    delta = chunk["response"]
                elif isinstance(chunk.get("choices"), list) and chunk["choices"]:
                    first = chunk["choices"][0] or {}
                    delta = str(((first.get("delta") or {}).get("content")) or ((first.get("message") or {}).get("content")) or first.get("text") or "")
            if delta:
                start_by = None
                yield delta
