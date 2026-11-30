from __future__ import annotations

import asyncio
import secrets
import time
import uuid

from .workspace import WorkspaceClient


def uuid7():
    value = (int(time.time() * 1000) << 80) | secrets.randbits(80)
    value = (value & ~(15 << 76)) | (7 << 76)
    value = (value & ~(3 << 62)) | (2 << 62)
    return str(uuid.UUID(int=value))


class UpstreamError(Exception):
    def __init__(self, status, code, message):
        super().__init__(message)
        self.status, self.code = status, code


def checked(response):
    try:
        data = response.json()
    except ValueError:
        raise UpstreamError(502, "upstream_invalid_response", "Upstream did not return JSON") from None
    if not response.is_success:
        error = data.get("error", {}) if isinstance(data, dict) else {}
        code = error.get("code", "upstream_http_error") if isinstance(error, dict) else "upstream_http_error"
        # Do not expose upstream bodies, cookies, or server paths.
        raise UpstreamError(response.status_code if response.status_code in {401, 402, 403, 409, 429} else 502,
                            str(code), f"Spiritt request failed (HTTP {response.status_code})")
    return data


class Upstream:
    def __init__(self, store, account, *, timeout=180):
        self.store, self.account, self.timeout = store, account, timeout
        self.client = WorkspaceClient(store.secret(account["id"]))

    async def __aenter__(self):
        await self.client.__aenter__()
        return self

    async def __aexit__(self, *args):
        self.store.save_secret(self.account["id"], {"cookies": self.client.cookies()})
        return await self.client.__aexit__(*args)

    async def request(self, method, path, **kwargs):
        response = await self.client.request(method, path, **kwargs)
        if response.status_code == 401 or response.is_redirect:
            refresh = await self.client.request("POST", "/_auth/function/refresh")
            if refresh.is_success:
                response = await self.client.request(method, path, **kwargs)
        if response.is_redirect:
            self.store.outcome(self.account["id"], 401)
            raise UpstreamError(401, "session_expired", "Workspace session expired; import a new session")
        if response.status_code in {401, 403, 402, 429}:
            self.store.outcome(self.account["id"], response.status_code)
        return checked(response)

    async def models(self):
        data = await self.request("GET", "/api/models")
        if not isinstance(data, dict) or not isinstance(data.get("models"), list):
            raise UpstreamError(502, "invalid_models", "Spiritt model catalog is invalid")
        return data

    async def upload(self, name, mime, body):
        data = await self.request("POST", "/api/upload", files={"file": (name, body, mime)},
                                  data={"uploadId": "spiritt2api-" + uuid.uuid4().hex})
        if not isinstance(data, dict) or not isinstance(data.get("path"), str):
            raise UpstreamError(502, "invalid_upload", "Spiritt upload did not return a path")
        return {"type": "image", "name": name, "path": data["path"], "mediaType": mime}

    async def complete(self, prompt, attachments, model, effort=None):
        catalog = await self.models()
        requested = model or "kay/kay-nano"
        chosen = next((m for m in catalog["models"] if m.get("providerID", "") + "/" + m.get("modelID", "") == requested), None)
        if chosen is None:
            raise UpstreamError(400, "unknown_model", "Select an exact id returned by /v1/models")
        if chosen.get("directChatAuthoritative") and not chosen.get("directChat"):
            raise UpstreamError(400, "unsupported_model", "Upstream marks this model unavailable for direct chat")
        effective_effort = effort or chosen.get("defaultEffort", "low")
        if effective_effort not in chosen.get("thinkingLevels", []):
            if chosen.get("thinkingLevels"):
                raise UpstreamError(400, "unsupported_effort", "Selected model does not support that reasoning effort")
            effective_effort = "off"
        request_id, submission_id = uuid7(), uuid7()
        payload = {"requestId": request_id, "submissionId": submission_id, "createdAt": int(time.time() * 1000),
                   "harness": "pi", "text": prompt, "attachments": attachments,
                   "model": {"providerID": chosen["providerID"], "modelID": chosen["modelID"]},
                   "reasoningEffort": effective_effort, "firstPromptCandidate": False}
        # No silent model/account substitution and no blind replay of a timed-out POST.
        data = await self.request("POST", "/api/chat/start", json=payload)
        conversation = data.get("conversationId") if isinstance(data, dict) else None
        import re
        if not isinstance(conversation, str) or not re.fullmatch(r"[a-zA-Z0-9_-]{1,100}", conversation):
            raise UpstreamError(502, "invalid_conversation", "Spiritt did not return a conversation id")
        history_path = f"/api/pi/conversations/{conversation}/history"
        deadline = time.monotonic() + self.timeout
        terminal = False
        try:
            while time.monotonic() < deadline:
                history = await self.request("GET", history_path)
                runs = history.get("runRecords", [])
                run = next((r for r in runs if submission_id in r.get("messageIds", []) or r.get("runId") == data.get("operationId")), None)
                if run and run.get("outcome") is not None:
                    terminal = True
                    if run["outcome"] != "completed":
                        raise UpstreamError(502, "upstream_run_failed", "Spiritt did not complete the requested turn")
                    messages = [m for m in history.get("messages", []) if m.get("role") == "assistant" and m.get("status") == "complete"]
                    if not messages:
                        raise UpstreamError(502, "empty_upstream_answer", "Spiritt completed without an assistant answer")
                    final = messages[-1]
                    answer = "".join(p.get("text", "") for p in final.get("parts", []) if p.get("type") == "text")
                    if not answer:
                        raise UpstreamError(502, "empty_upstream_answer", "Spiritt did not return a text answer")
                    totals = {"prompt_tokens": 0, "completion_tokens": 0, "total_tokens": 0}
                    for m in messages:
                        usage = m.get("metadata", {}).get("usage", {})
                        totals["prompt_tokens"] += sum(usage.get(k, 0) or 0 for k in ("input", "cacheRead", "cacheWrite"))
                        totals["completion_tokens"] += usage.get("output", 0) or 0
                        totals["total_tokens"] += usage.get("totalTokens", 0) or 0
                    self.store.outcome(self.account["id"], 200)
                    return {"text": answer, "usage": totals, "conversation_id": conversation,
                            "model": requested, "upstream_model": final.get("metadata", {}).get("model")}
                await asyncio.sleep(0.8)
            raise UpstreamError(504, "upstream_timeout", "Spiritt generation timed out; do not blindly retry")
        finally:
            if not terminal:
                try:
                    await self.client.request("POST", f"/api/pi/conversations/{conversation}/abort",
                                              json={"operationId": data.get("operationId")})
                except Exception:
                    pass
