import base64
import io
import json

import pytest
from fastapi.testclient import TestClient
from PIL import Image

from spiritt2api.api import create_app
from spiritt2api.content import decode_data_url, extract_text, prepare_messages
from spiritt2api.toolbridge import ToolBridge


TOOL = {"type": "function", "function": {"name": "add", "description": "Add two integers",
        "parameters": {"type": "object", "properties": {"a": {"type": "integer"}, "b": {"type": "integer"}},
                       "required": ["a", "b"], "additionalProperties": False}}}


class MockUpstream:
    requests = []
    uploads = []
    answer = "HELLO"

    def __init__(self, *args):
        pass

    async def __aenter__(self):
        return self

    async def __aexit__(self, *args):
        pass

    async def models(self):
        return {"models": [{"providerID": "kay", "modelID": "kay-nano", "directChat": True}]}

    async def upload(self, name, mime, body):
        self.uploads.append((name, mime, body))
        return {"type": "image", "name": name, "path": "/uploads/test.png", "mediaType": mime}

    async def complete(self, prompt, attachments, model, effort):
        self.requests.append((prompt, attachments, model, effort))
        return {"text": self.answer, "model": model or "kay/kay-nano", "conversation_id": "pi_test",
                "usage": {"prompt_tokens": 2, "completion_tokens": 1, "total_tokens": 3}}


@pytest.fixture
def client(tmp_path):
    MockUpstream.requests = []
    MockUpstream.uploads = []
    MockUpstream.answer = "HELLO"
    app = create_app(tmp_path, upstream_factory=MockUpstream)
    s = app.state.store
    a = s.ensure_account("test@gmail.com")
    s.save_secret(a["id"], {"scope": "workspace"}, "authenticated")
    with TestClient(app) as c:
        c.headers["Authorization"] = "Bearer " + s.api_key
        yield c, s


def test_auth_and_health(client):
    c, _ = client
    assert c.get("/health", headers={"Authorization": "bad"}).status_code == 200
    assert c.get("/v1/models", headers={"Authorization": "bad"}).status_code == 401
    assert c.get("/admin/accounts").status_code == 401
    assert c.get("/v1/models").json()["data"][0]["id"] == "kay/kay-nano"


def test_plain_and_sse(client):
    c, _ = client
    body = {"model": "kay/kay-nano", "messages": [{"role": "user", "content": "Say hello"}]}
    response = c.post("/v1/chat/completions", json=body)
    assert response.status_code == 200
    assert response.json()["choices"][0]["message"]["content"] == "HELLO"
    response = c.post("/v1/chat/completions", json={**body, "stream": True, "stream_options": {"include_usage": True}})
    assert response.status_code == 200
    assert response.text.endswith("data: [DONE]\n\n")
    chunks = [json.loads(line[6:]) for line in response.text.splitlines() if line.startswith("data: {")]
    assert any(x.get("usage", {}).get("total_tokens") == 3 for x in chunks)


def test_tool_call_and_result_roundtrip(client):
    c, _ = client
    MockUpstream.answer = '{"content":null,"tool_calls":[{"name":"add","arguments":{"a":19,"b":23}}]}'
    messages = [{"role": "user", "content": "Use add to sum 19 and 23"}]
    r = c.post("/v1/chat/completions", json={"messages": messages, "tools": [TOOL], "tool_choice": "required"})
    assert r.status_code == 200
    choice = r.json()["choices"][0]
    assert choice["finish_reason"] == "tool_calls"
    message = choice["message"]
    call = message["tool_calls"][0]
    assert json.loads(call["function"]["arguments"]) == {"a": 19, "b": 23}
    MockUpstream.answer = "42"
    r = c.post("/v1/chat/completions", json={"messages": [*messages, message,
        {"role": "tool", "tool_call_id": call["id"], "content": "42"}]})
    assert r.status_code == 200 and r.json()["choices"][0]["message"]["content"] == "42"
    assert "tool_call_id" in MockUpstream.requests[-1][0]


def test_invalid_tool_output_is_not_executed(client):
    c, _ = client
    MockUpstream.answer = '{"content":null,"tool_calls":[{"name":"shell","arguments":{}}]}'
    r = c.post("/v1/chat/completions", json={"messages": [{"role": "user", "content": "test"}], "tools": [TOOL]})
    assert r.status_code == 502 and r.json()["error"]["code"] == "invalid_tool_response"


def test_files_and_images(client):
    c, _ = client
    r = c.post("/v1/files", files={"file": ("marker.txt", b"DOC_TEST_2468", "text/plain")})
    assert r.status_code == 200
    file_id = r.json()["id"]
    assert c.get(f"/v1/files/{file_id}/content").content == b"DOC_TEST_2468"
    image = io.BytesIO()
    Image.new("RGB", (10, 10), "red").save(image, "PNG")
    data_url = "data:image/png;base64," + base64.b64encode(image.getvalue()).decode()
    r = c.post("/v1/chat/completions", json={"messages": [{"role": "user", "content": [
        {"type": "text", "text": "Read these"}, {"type": "file", "file": {"file_id": file_id}},
        {"type": "image_url", "image_url": {"url": data_url}}]}]})
    assert r.status_code == 200
    prompt, attachments, _, _ = MockUpstream.requests[-1]
    assert "DOC_TEST_2468" in prompt
    assert len(attachments) == 1 and MockUpstream.uploads[0][2] == image.getvalue()


@pytest.mark.parametrize("extra", [{"messages": []}])
def test_reject_invalid_messages(client, extra):
    c, _ = client
    r = c.post("/v1/chat/completions", json={"messages": [{"role": "user", "content": "Hi"}], **extra})
    assert r.status_code == 400


@pytest.mark.parametrize("url", ["http://127.0.0.1/private", "file:///etc/passwd", "https://example.com/image.png"])
def test_remote_images_not_fetched(url):
    with pytest.raises(ValueError):
        decode_data_url(url)


def test_external_schema_ref_rejected():
    bad = {"type": "function", "function": {"name": "bad", "parameters": {"$ref": "https://example.com/schema"}}}
    with pytest.raises(ValueError):
        ToolBridge([bad])


@pytest.mark.parametrize("text", ["not json", '{"content":null,"tool_calls":[]}',
    '{"content":null,"tool_calls":[{"name":"add","arguments":{"a":"bad","b":2}}]}'])
def test_required_schema_validation(text):
    with pytest.raises(ValueError):
        ToolBridge([TOOL], "required").parse(text)


def test_no_orphan_tool_messages(client):
    c, _ = client
    assert c.post("/v1/chat/completions", json={"messages": [
        {"role": "tool", "tool_call_id": "unknown", "content": "x"}]}).status_code == 400


@pytest.mark.parametrize("extra", [{"tool_choice": []}, {"model": []},
    {"tools": [{"type": "function", "function": []}]}])
def test_bad_parameter_types_fail_closed(client, extra):
    c, _ = client
    response = c.post("/v1/chat/completions", json={"messages": [{"role": "user", "content": "test"}], **extra})
    assert response.status_code == 400


def test_utf8_file_and_docx_pdf():
    assert extract_text("test.txt", "text/plain", "中文".encode()) == "中文"
    with pytest.raises(ValueError):
        extract_text("bad.exe", "application/octet-stream", b"MZ")
    from docx import Document
    doc = Document()
    doc.add_paragraph("DOCX_MARKER")
    buffer = io.BytesIO()
    doc.save(buffer)
    assert "DOCX_MARKER" in extract_text("sample.docx", "application/octet-stream", buffer.getvalue())
    from pypdf import PdfWriter
    from pypdf.generic import DictionaryObject, NameObject, DecodedStreamObject
    writer = PdfWriter()
    page = writer.add_blank_page(width=200, height=200)
    font = DictionaryObject({NameObject("/Type"): NameObject("/Font"), NameObject("/Subtype"): NameObject("/Type1"),
                             NameObject("/BaseFont"): NameObject("/Helvetica")})
    page[NameObject("/Resources")] = DictionaryObject({NameObject("/Font"): DictionaryObject({NameObject("/F1"): writer._add_object(font)})})
    content = DecodedStreamObject()
    content.set_data(b"BT /F1 12 Tf 10 100 Td (PDF_MARKER_417) Tj ET")
    page[NameObject("/Contents")] = writer._add_object(content)
    buffer = io.BytesIO()
    writer.write(buffer)
    assert "PDF_MARKER_417" in extract_text("test.pdf", "application/pdf", buffer.getvalue())


@pytest.mark.parametrize("extra", [
    {"max_tokens": 256}, {"max_completion_tokens": 256},
    {"temperature": 0.7, "top_p": 0.9, "frequency_penalty": 0, "presence_penalty": 0},
    {"stop": ["END"], "seed": 42, "n": 2},
    {"response_format": {"type": "json_object"}, "logprobs": False, "top_logprobs": 0},
    {"metadata": {"private": "do-not-forward"}, "store": False, "service_tier": "auto"},
    {"vendor_extra": {"arbitrary": [1, 2]}, "max_tokens": "client-supplied"},
    {"stream_options": [], "reasoning_effort": {}, "stream": "yes"},
])
def test_optional_client_parameters_do_not_block_chat(client, extra):
    c, _ = client
    response = c.post("/v1/chat/completions", json={
        "model": "litellm/vertex_ai/gemini-3.8-flash",
        "messages": [{"role": "user", "content": "Hi"}], **extra})
    assert response.status_code == 200
    assert response.json()["choices"][0]["message"]["content"] == "HELLO"
    assert MockUpstream.requests[-1][2] == "litellm/vertex_ai/gemini-3.8-flash"
    assert "do-not-forward" not in MockUpstream.requests[-1][0]
    expected = set(extra) - {"stream", "stream_options"}
    assert expected <= set(response.json().get("spiritt_ignored_parameters", []))


def test_optional_parameters_with_stream_and_tools(client):
    c, _ = client
    MockUpstream.answer = '{"content":null,"tool_calls":[{"name":"add","arguments":{"a":1,"b":2}}]}'
    response = c.post("/v1/chat/completions", json={
        "messages": [{"role": "user", "content": "Add 1 and 2"}],
        "tools": [TOOL], "tool_choice": "required", "stream": True,
        "max_tokens": 20, "temperature": 0.1,
        "stream_options": {"include_usage": True, "include_obfuscation": False}})
    assert response.status_code == 200
    assert response.headers["x-spiritt-ignored-parameter-count"] == "2"
    chunks = [json.loads(line[6:]) for line in response.text.splitlines() if line.startswith("data: {")]
    assert any(x.get("usage") for x in chunks)
    assert any(x["choices"] and x["choices"][0]["finish_reason"] == "tool_calls" for x in chunks)
    assert chunks[0]["spiritt_ignored_parameters"] == ["max_tokens", "temperature"]
    assert response.text.endswith("data: [DONE]\n\n")


def test_arbitrary_optional_key_cannot_inject_response_headers(client):
    c, _ = client
    response = c.post("/v1/chat/completions", json={
        "messages": [{"role": "user", "content": "Hi"}], "evil\r\nInjected: yes": 123})
    assert response.status_code == 200
    assert "injected" not in response.headers
    assert response.headers["x-spiritt-ignored-parameter-count"] == "1"
