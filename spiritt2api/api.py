from __future__ import annotations

import asyncio
import json
import secrets
import time
import uuid
from contextlib import asynccontextmanager
from pathlib import Path

import httpx
from fastapi import FastAPI, File, Form, HTTPException, Request, UploadFile
from fastapi.responses import JSONResponse, Response, StreamingResponse
from jsonschema.exceptions import SchemaError

from .content import MAX_FILE, extract_text, prepare_messages, validate_image
from .store import Store
from .pool import PoolManager, PoolUnavailable
from .dashboard import install_dashboard
from .toolbridge import ToolBridge
from .model_catalog import public_models
from .upstream import Upstream, UpstreamError


def create_app(directory: Path, *, upstream_factory=Upstream, background=None, client_factory=None):
    store = Store(directory)
    pool = PoolManager(store, **({"client_factory": client_factory} if client_factory else {}))
    if background is None:
        background = upstream_factory is Upstream

    @asynccontextmanager
    async def lifespan(app):
        if background:
            pool.start()
        try:
            yield
        finally:
            await pool.stop()
            store.close()

    app = FastAPI(title="Spiritt2api", version="0.1.0", lifespan=lifespan)
    app.state.store = store
    app.state.pool = pool
    admin = install_dashboard(app, store, pool)

    @app.middleware("http")
    async def guard(request: Request, call_next):
        path = request.url.path
        public = path in {"/health", "/", "/dashboard", "/admin/login"} or path.startswith("/static/")
        if path.startswith("/admin/"):
            rejection = admin.authorize(request, public=public)
            if rejection:
                return rejection
        elif not public:
            token = request.headers.get("authorization", "").removeprefix("Bearer ")
            expected = store.api_key
            if not token or not secrets.compare_digest(token.encode(), expected.encode()):
                return JSONResponse({"error": {"message": "Invalid API key", "type": "authentication_error"}}, status_code=401)
        if request.method in {"POST", "PUT", "PATCH"}:
            body = bytearray()
            async for chunk in request.stream():
                body.extend(chunk)
                if len(body) > 24 * 1024 * 1024:
                    return JSONResponse({"error": {"message": "Request exceeds 24 MiB", "type": "invalid_request_error"}}, status_code=413)
            request._body = bytes(body)
        response = await call_next(request)
        response.headers["X-Content-Type-Options"] = "nosniff"
        response.headers["Referrer-Policy"] = "no-referrer"
        response.headers["Cache-Control"] = "no-store"
        response.headers["Content-Security-Policy"] = "default-src 'self'; script-src 'self'; style-src 'self'; img-src 'self' data:; connect-src 'self'; frame-ancestors 'none'; base-uri 'none'; form-action 'self'"
        return response

    @app.exception_handler(UpstreamError)
    async def upstream_error(request, error):
        return JSONResponse({"error": {"message": str(error), "code": error.code, "type": "upstream_error"}}, status_code=error.status)

    @app.exception_handler(httpx.HTTPError)
    async def network_error(request, error):
        return JSONResponse({"error": {"message": "Upstream network error; request was not automatically replayed", "type": "upstream_error"}}, status_code=502)

    @app.exception_handler(PoolUnavailable)
    async def pool_error(request, error):
        return JSONResponse({"error": {"message": str(error), "type": "pool_unavailable"}}, status_code=503)

    @app.get("/health")
    async def health():
        return {"status": "ok", "browser_required": False, "function_calling": "validated-prompt-adapter",
                "streaming": "buffered-sse"}

    @app.get("/v1/models")
    async def models():
        async with pool.lease("models") as account:
            async with upstream_factory(store, account) as upstream:
                catalog = await upstream.models()
        return {"object": "list", "data": public_models(catalog["models"])}

    @app.post("/v1/files")
    async def upload_file(file: UploadFile = File(...), purpose: str = Form("assistants")):
        body = await file.read(MAX_FILE + 1)
        name = Path((file.filename or "file.txt").replace("\\", "/")).name
        mime = file.content_type or "application/octet-stream"
        try:
            if mime.startswith("image/"):
                mime = validate_image(body)
            else:
                await asyncio.to_thread(extract_text, name, mime, body)
        except (ValueError, OSError) as error:
            raise HTTPException(400, str(error)) from None
        stored = store.put_file(name, mime, body)
        return {"id": stored["id"], "object": "file", "bytes": stored["size"], "filename": name,
                "created_at": int(stored["created"]), "purpose": purpose}

    @app.get("/v1/files/{file_id}")
    async def file_info(file_id: str):
        try:
            file = store.file(file_id, include_body=False)
        except KeyError:
            raise HTTPException(404, "File not found") from None
        return {"id": file["id"], "object": "file", "bytes": file["size"], "filename": file["name"],
                "created_at": int(file["created"]), "purpose": "assistants"}

    @app.get("/v1/files/{file_id}/content")
    async def file_content(file_id: str):
        try:
            file = store.file(file_id)
        except KeyError:
            raise HTTPException(404, "File not found") from None
        return Response(file["body"], media_type=file["mime"])

    @app.post("/v1/chat/completions")
    async def completions(request: Request):
        try:
            body = await request.json()
            if not isinstance(body, dict):
                raise ValueError("Request must be a JSON object")
            # This endpoint adapts a non-OpenAI upstream. Optional client knobs must
            # never block a chat merely because that upstream has no equivalent.
            consumed = {"model", "messages", "tools", "tool_choice", "parallel_tool_calls",
                        "stream", "stream_options", "reasoning_effort"}
            ignored_parameters = sorted(set(body) - consumed)
            streaming = body.get("stream") is True
            options = body.get("stream_options")
            if not isinstance(options, dict):
                options = {}
            effort = body.get("reasoning_effort")
            if effort is not None and not isinstance(effort, str):
                ignored_parameters.append("reasoning_effort")
                effort = None
            if body.get("model") is not None and not isinstance(body["model"], str):
                raise ValueError("model must be a string")
            bridge = ToolBridge(body.get("tools"), body.get("tool_choice"), body.get("parallel_tool_calls") is not False)
            async with pool.lease("chat") as account:
                async with upstream_factory(store, account) as upstream:
                    messages, attachments = await prepare_messages(body.get("messages"), store, upstream.upload)
                    result = await upstream.complete(bridge.prompt(messages), attachments, body.get("model"), effort)
            try:
                message, finish = bridge.parse(result["text"])
            except ValueError as error:
                raise UpstreamError(502, "invalid_tool_response", str(error)) from None
        except KeyError:
            raise HTTPException(400, "Unknown file_id or invalid request") from None
        except (ValueError, SchemaError) as error:
            raise HTTPException(400, str(error)) from None
        completion = {"id": "chatcmpl-" + uuid.uuid4().hex, "object": "chat.completion", "created": int(time.time()),
                      "model": result["model"], "choices": [{"index": 0, "message": message, "finish_reason": finish}],
                      "usage": result["usage"], "spiritt_conversation_id": result["conversation_id"],
                      "spiritt_upstream_model": result.get("upstream_model")}
        if result.get("base_model") is not None:
            completion["spiritt_base_model"] = result["base_model"]
            completion["spiritt_reasoning_effort"] = result["reasoning_effort"]
        headers = {}
        if ignored_parameters:
            # Expose names, never their potentially sensitive values. The count-only
            # header cannot be used for header injection with arbitrary JSON keys.
            completion["spiritt_ignored_parameters"] = ignored_parameters
            headers["X-Spiritt-Ignored-Parameter-Count"] = str(len(ignored_parameters))
        if not streaming:
            return JSONResponse(completion, headers=headers)

        async def stream():
            base = {k: completion[k] for k in ("id", "created", "model")}
            base["object"] = "chat.completion.chunk"
            if "spiritt_reasoning_effort" in completion:
                base["spiritt_base_model"] = completion["spiritt_base_model"]
                base["spiritt_reasoning_effort"] = completion["spiritt_reasoning_effort"]
            if ignored_parameters:
                base["spiritt_ignored_parameters"] = ignored_parameters
            def chunk(delta, reason=None):
                return "data: " + json.dumps({**base, "choices": [{"index": 0, "delta": delta, "finish_reason": reason}]}, ensure_ascii=False) + "\n\n"
            yield chunk({"role": "assistant", "content": ""})
            if message.get("tool_calls"):
                yield chunk({"tool_calls": [{"index": i, **call} for i, call in enumerate(message["tool_calls"])]})
            else:
                for offset in range(0, len(message["content"]), 120):
                    yield chunk({"content": message["content"][offset:offset + 120]})
            yield chunk({}, finish)
            if options.get("include_usage") is True:
                yield "data: " + json.dumps({**base, "choices": [], "usage": result["usage"]}) + "\n\n"
            yield "data: [DONE]\n\n"
        return StreamingResponse(stream(), media_type="text/event-stream", headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no", **headers})

    return app
