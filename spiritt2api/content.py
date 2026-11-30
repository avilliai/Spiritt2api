"""Bounded local file decoding. Never fetch arbitrary URLs or open user paths."""
from __future__ import annotations

import base64
import io
import re
import zipfile
from pathlib import Path

from PIL import Image

MAX_FILE = 10 * 1024 * 1024
MAX_TEXT = 200_000


def decode_data_url(value: str):
    if not isinstance(value, str) or len(value) > MAX_FILE * 4 // 3 + 1024:
        raise ValueError("Data URL exceeds 10 MiB")
    match = re.fullmatch(r"data:([\w.+/-]+);base64,([A-Za-z0-9+/=\r\n]+)", value)
    if not match:
        raise ValueError("Use a base64 data URL or a locally uploaded file_id; remote URLs are not fetched")
    try:
        body = base64.b64decode(match[2].replace("\r", "").replace("\n", ""), validate=True)
    except ValueError:
        raise ValueError("Invalid base64 data") from None
    if len(body) > MAX_FILE:
        raise ValueError("File exceeds 10 MiB")
    return match[1].lower(), body


def validate_image(body: bytes):
    if len(body) > MAX_FILE:
        raise ValueError("Image exceeds 10 MiB")
    try:
        with Image.open(io.BytesIO(body)) as im:
            if im.width * im.height > 25_000_000 or im.format not in {"PNG", "JPEG", "WEBP", "GIF"}:
                raise ValueError("Unsupported or oversized image")
            mime = Image.MIME[im.format]
            im.verify()
            return mime
    except (OSError, Image.DecompressionBombError) as exc:
        raise ValueError("Invalid image") from exc


def extract_text(name: str, mime: str, body: bytes):
    if len(body) > MAX_FILE:
        raise ValueError("File exceeds 10 MiB")
    suffix = Path(name).suffix.lower()
    if suffix == ".pdf" or mime == "application/pdf":
        from pypdf import PdfReader
        reader = PdfReader(io.BytesIO(body))
        if reader.is_encrypted or len(reader.pages) > 100:
            raise ValueError("PDF must be unencrypted and contain at most 100 pages")
        text = "\n".join(page.extract_text() or "" for page in reader.pages)
        if not text.strip():
            raise ValueError("PDF has no extractable text; supply page images for scanned documents")
    elif suffix == ".docx":
        from docx import Document
        with zipfile.ZipFile(io.BytesIO(body)) as archive:
            if sum(item.file_size for item in archive.infolist()) > 30 * 1024 * 1024:
                raise ValueError("Expanded DOCX exceeds 30 MiB")
        document = Document(io.BytesIO(body))
        text = "\n".join([p.text for p in document.paragraphs] +
                         ["\t".join(c.text for c in row.cells) for table in document.tables for row in table.rows])
    elif mime.startswith("text/") or suffix in {".txt", ".md", ".csv", ".json", ".xml", ".py", ".js", ".log", ".yaml", ".yml"}:
        try:
            text = body.decode("utf-8-sig")
        except UnicodeError:
            raise ValueError("Text files must use UTF-8") from None
    else:
        raise ValueError("Supported files: UTF-8 text/CSV/JSON/Markdown, PDF, DOCX, PNG/JPEG/WEBP/GIF")
    if len(text) > MAX_TEXT:
        raise ValueError("Extracted file text exceeds 200,000 characters; split the file")
    return text


async def prepare_messages(messages, store, upload):
    if not isinstance(messages, list) or not 1 <= len(messages) <= 128:
        raise ValueError("messages must contain 1..128 entries")
    result, attachments = [], []
    calls, resolved = set(), set()
    total_text = 0
    for message in messages:
        if not isinstance(message, dict) or message.get("role") not in {"system", "developer", "user", "assistant", "tool"}:
            raise ValueError("Invalid message role")
        row = {"role": message["role"]}
        if message.get("tool_calls"):
            if row["role"] != "assistant" or not isinstance(message["tool_calls"], list):
                raise ValueError("tool_calls require an assistant message")
            for call in message["tool_calls"]:
                if not isinstance(call, dict) or not isinstance(call.get("id"), str) or call["id"] in calls:
                    raise ValueError("Invalid or duplicate tool call id")
                calls.add(call["id"])
            row["tool_calls"] = message["tool_calls"]
        if row["role"] == "tool":
            call_id = message.get("tool_call_id")
            if call_id not in calls or call_id in resolved:
                raise ValueError("tool message requires an unresolved preceding tool_call_id")
            resolved.add(call_id)
            row["tool_call_id"] = call_id
        content = message.get("content")
        if content is None and row.get("tool_calls"):
            content = ""
        if isinstance(content, str):
            row["content"] = content
        elif isinstance(content, list):
            if row["role"] != "user":
                raise ValueError("Multimodal content is supported only for user messages")
            parts = []
            for part in content:
                if not isinstance(part, dict):
                    raise ValueError("Invalid content part")
                if part.get("type") == "text":
                    if not isinstance(part.get("text"), str):
                        raise ValueError("Invalid text part")
                    parts.append(part)
                    continue
                if part.get("type") == "image_url":
                    payload = part.get("image_url", {})
                    if not isinstance(payload, dict):
                        raise ValueError("image_url must be an object")
                    mime, body = decode_data_url(payload.get("url"))
                    mime = validate_image(body)
                    name = "image." + {"image/png": "png", "image/jpeg": "jpg", "image/gif": "gif", "image/webp": "webp"}[mime]
                elif part.get("type") == "file":
                    payload = part.get("file", {})
                    if not isinstance(payload, dict):
                        raise ValueError("file must be an object")
                    if payload.get("file_id"):
                        if not isinstance(payload["file_id"], str):
                            raise ValueError("file_id must be a string")
                        record = store.file(payload["file_id"])
                        name, mime, body = record["name"], record["mime"], record["body"]
                    else:
                        if not isinstance(payload.get("filename", "file.txt"), str):
                            raise ValueError("filename must be a string")
                        name = Path(payload.get("filename", "file.txt").replace("\\", "/")).name
                        mime, body = decode_data_url(payload.get("file_data"))
                else:
                    raise ValueError("Unsupported content part")
                if mime.startswith("image/"):
                    mime = validate_image(body)
                    if len(attachments) >= 8:
                        raise ValueError("At most 8 images per request")
                    attachment = await upload(name, mime, body)
                    attachments.append(attachment)
                    parts.append({"type": "text", "text": f"[Attached image {len(attachments)}: {name}]"})
                else:
                    text = extract_text(name, mime, body)
                    parts.append({"type": "file_text", "filename": name, "text": text})
            row["content"] = parts
        else:
            raise ValueError("Message content must be text or content parts")
        import json
        total_text += len(json.dumps(row, ensure_ascii=False))
        if total_text > MAX_TEXT:
            raise ValueError("Combined messages exceed 200,000 characters")
        result.append(row)
    if calls - resolved:
        raise ValueError("All preceding tool calls must have a matching tool result")
    return result, attachments
