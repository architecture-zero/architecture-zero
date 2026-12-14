"""The picker leaves out a Local group with no model to chat with (2026-12-13).

Found 2026-12-11 on az-thestatic-tv and read fleet-wide 2026-12-13: since the
Stage 5 cutover the VM's one Ollama holds only the embedder, which the picker
rightly leaves out (`_ollama_can_chat`), so every surface with its Ollama
toggle on drew a "Local" group with nothing in it. The same when Ollama does
not answer.

FIX: an Ollama holding only an embedder, or one that does not answer, adds
no "ollama" group. CONTROL: an Ollama with a chat model keeps its group.
"""
import app.routers.settings as settings_router


class _Answer:
    status_code = 200

    def __init__(self, body):
        self._body = body

    def json(self):
        return self._body


def _groups(monkeypatch, client, admin_headers, get):
    monkeypatch.setattr(settings_router, "offered_providers", lambda: {"ollama"})
    monkeypatch.setattr(settings_router, "_ollama_get", get)
    r = client.get("/api/models", headers=admin_headers)
    assert r.status_code == 200, r.text
    return {g["provider"]: g["models"] for g in r.json()["groups"]}


def test_fix_an_ollama_holding_only_the_embedder_adds_no_group(monkeypatch, client, admin_headers):
    groups = _groups(monkeypatch, client, admin_headers, lambda path, timeout=5: _Answer(
        {"models": [{"name": "nomic-embed-text:latest", "capabilities": ["embedding"]}]}))
    assert "ollama" not in groups


def test_fix_an_ollama_that_does_not_answer_adds_no_group(monkeypatch, client, admin_headers):
    def down(path, timeout=5):
        raise ConnectionError("no answer")
    assert "ollama" not in _groups(monkeypatch, client, admin_headers, down)


def test_control_an_ollama_with_a_chat_model_keeps_its_group(monkeypatch, client, admin_headers):
    groups = _groups(monkeypatch, client, admin_headers, lambda path, timeout=5: _Answer(
        {"models": [{"name": "nomic-embed-text:latest", "capabilities": ["embedding"]},
                    {"name": "qwen3.6:27b", "capabilities": ["completion"]}]}))
    assert [m["value"] for m in groups["ollama"]] == ["qwen3.6:27b"]
