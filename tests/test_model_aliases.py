import copy
import json

import pytest
from fastapi.testclient import TestClient

from spiritt2api.api import create_app
from spiritt2api.model_catalog import effective_effort, model_index, public_models
from spiritt2api.upstream import Upstream


MODEL = {"providerID": "litellm", "modelID": "vertex_ai/gemini-3.8-flash",
         "thinkingLevels": ["minimal", "low", "medium", "high"],
         "directChat": True, "directChatAuthoritative": True}
BASE = "litellm/vertex_ai/gemini-3.8-flash"


class RecordingUpstream(Upstream):
    calls = []

    def __init__(self, store, account):
        self.store, self.account = store, account
        self.timeout = 1
        self.payload = None

    async def __aenter__(self):
        return self

    async def __aexit__(self, *args):
        pass

    async def request(self, method, path, **kwargs):
        if path == "/api/models":
            return {"models": [copy.deepcopy(MODEL)]}
        if path == "/api/chat/start":
            self.payload = kwargs["json"]
            self.calls.append(self.payload)
            return {"conversationId": "test", "operationId": "test_run"}
        if path == "/api/pi/conversations/test/history":
            return {"runRecords": [{"runId": "test_run", "outcome": "completed"}],
                    "messages": [{"role": "assistant", "status": "complete",
                                  "parts": [{"type": "text", "text": "THINKING_OK"}],
                                  "metadata": {"model": MODEL["modelID"]}}]}
        raise AssertionError((method, path))


@pytest.fixture
def client(tmp_path):
    RecordingUpstream.calls = []
    app = create_app(tmp_path, upstream_factory=RecordingUpstream)
    account = app.state.store.ensure_account("fixture@example.invalid")
    app.state.store.save_secret(account["id"], {"scope": "workspace"}, "authenticated")
    with TestClient(app) as c:
        c.headers["Authorization"] = "Bearer " + app.state.store.api_key
        yield c


def test_catalog_exposes_real_model_and_all_thinking_variants(client):
    response = client.get("/v1/models")
    assert response.status_code == 200
    rows = {row["id"]: row for row in response.json()["data"]}
    assert BASE in rows
    for level in MODEL["thinkingLevels"]:
        for alias in [BASE + "-" + level, "gemini-3.8-flash-" + level]:
            assert rows[alias]["reasoning_effort"] == level
            assert rows[alias]["base_model"] == BASE
    assert "gemini-3.8-flash-xhigh" not in rows


@pytest.mark.parametrize("level", MODEL["thinkingLevels"])
@pytest.mark.parametrize("prefix", [BASE, "gemini-3.8-flash"])
def test_alias_sends_exact_upstream_model_and_effort(client, prefix, level):
    alias = prefix + "-" + level
    response = client.post("/v1/chat/completions", json={
        "model": alias, "messages": [{"role": "user", "content": "Hi"}],
        "max_tokens": 64, "reasoning_effort": "not-a-supported-effort"})
    assert response.status_code == 200
    payload = RecordingUpstream.calls[-1]
    assert payload["model"] == {"providerID": MODEL["providerID"], "modelID": MODEL["modelID"]}
    assert payload["reasoningEffort"] == level
    data = response.json()
    assert data["model"] == alias
    assert data["spiritt_base_model"] == BASE
    assert data["spiritt_reasoning_effort"] == level


def test_base_model_with_explicit_effort_and_default(client):
    for effort, expected in [("high", "high"), (None, "low"), ("invalid-optional-hint", "low")]:
        response = client.post("/v1/chat/completions", json={
            "model": BASE, "messages": [{"role": "user", "content": "Hi"}], "reasoning_effort": effort})
        assert response.status_code == 200
        assert RecordingUpstream.calls[-1]["reasoningEffort"] == expected


def test_stream_reports_selected_effort(client):
    response = client.post("/v1/chat/completions", json={
        "model": "gemini-3.8-flash-medium", "messages": [{"role": "user", "content": "Hi"}],
        "stream": True, "max_tokens": 20})
    assert response.status_code == 200
    first = json.loads(response.text.splitlines()[0][6:])
    assert first["spiritt_reasoning_effort"] == "medium"
    assert first["model"] == "gemini-3.8-flash-medium"
    assert response.text.endswith("data: [DONE]\n\n")


def test_ambiguous_short_aliases_are_not_guessed():
    other = {**MODEL, "providerID": "other"}
    index = model_index([MODEL, other])
    assert "gemini-3.8-flash-medium" not in index
    assert BASE + "-medium" in index
    assert "other/vertex_ai/gemini-3.8-flash-medium" in index


def test_original_model_id_wins_over_alias_collision():
    original = {"providerID": "litellm", "modelID": "vertex_ai/gemini-3.8-flash-high"}
    index = model_index([MODEL, original])
    assert index[BASE + "-high"].model is original
    assert index[BASE + "-high"].effort is None


def test_unavailable_models_do_not_gain_thinking_variants():
    rows = public_models([{**MODEL, "directChat": False}])
    assert [row["id"] for row in rows] == [BASE]


def test_defaults_follow_catalog_and_new_levels_are_dynamic():
    model = {**MODEL, "defaultEffort": "medium", "thinkingLevels": ["medium", "max"]}
    index = model_index([model])
    assert "gemini-3.8-flash-max" in index
    assert effective_effort(index[BASE]) == "medium"
    assert effective_effort(index[BASE + "-max"], "medium") == "max"
    assert effective_effort(model_index([{"providerID": "p", "modelID": "plain"}])["p/plain"]) == "off"
