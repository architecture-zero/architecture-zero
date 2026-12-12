"""The chat picker offers only the local models that can chat (2026-12-11).

GET /api/models listed every model Ollama holds, so an embedding model sat in
the picker beside the chat models - `nomic-embed-text`, the one every
surface's ingest uses. Picked, every turn fails: an embedding model cannot
answer a chat. Read live 2026-12-11: Ollama 0.40.19 lists
`capabilities: ['embedding']` for it and `['completion', ...]` for each chat
model.

Ollama names what a model can do in /api/tags' `capabilities` (0.40.19 has
the field; 0.22.1 does not, read the same day). On an older Ollama the name
is the only signal: "embed" in it.

FIX: a model whose capabilities lack "completion" is left out - one without
"embed" in its name too; and on an older Ollama a name with "embed" in it is
left out. CONTROL: a model with "completion" stays, even with "embed" in its
name (the field decides when it is there); on an older Ollama every other
name stays; a malformed field reads as no field.
"""
import app.routers.settings as settings_router


class _Answer:
    """What _ollama_get returns, as far as the route reads it."""

    status_code = 200

    def __init__(self, body):
        self._body = body

    def json(self):
        return self._body


def _local_models(monkeypatch, client, admin_headers, models) -> list:
    monkeypatch.setattr(settings_router, "offered_providers", lambda: {"ollama"})
    monkeypatch.setattr(settings_router, "_ollama_get",
                        lambda path, timeout=5: _Answer({"models": models}))
    r = client.get("/api/models", headers=admin_headers)
    assert r.status_code == 200, r.text
    groups = {g["provider"]: g["models"] for g in r.json()["groups"]}
    return [m["value"] for m in groups["ollama"]]


def test_a_model_that_cannot_complete_is_not_offered_to_chat(
        monkeypatch, client, admin_headers):
    """FIX: Ollama says these only embed (bge-m3's name does not say so)."""
    names = _local_models(monkeypatch, client, admin_headers, [
        {"name": "qwen3.6:27b", "capabilities": ["completion", "vision", "tools", "thinking"]},
        {"name": "nomic-embed-text:latest", "capabilities": ["embedding"]},
        {"name": "bge-m3:latest", "capabilities": ["embedding"]},
        {"name": "mistral:7b", "capabilities": ["completion", "tools"]},
    ])
    assert names == ["qwen3.6:27b", "mistral:7b"]


def test_the_field_decides_over_the_name(monkeypatch, client, admin_headers):
    """CONTROL: a model that completes stays, whatever its name says."""
    names = _local_models(monkeypatch, client, admin_headers, [
        {"name": "embedded-chat:7b", "capabilities": ["completion"]},
    ])
    assert names == ["embedded-chat:7b"]


def test_an_older_ollama_leaves_out_a_name_with_embed(monkeypatch, client, admin_headers):
    """FIX and CONTROL on an Ollama with no capabilities field: the name decides."""
    names = _local_models(monkeypatch, client, admin_headers, [
        {"name": "qwen2.5:7b"},
        {"name": "nomic-embed-text:latest"},
        {"name": "mxbai-embed-large:latest"},
    ])
    assert names == ["qwen2.5:7b"]


def test_a_capabilities_value_that_is_not_a_list_reads_as_absent(
        monkeypatch, client, admin_headers):
    """CONTROL: a malformed field falls back to the name, as no field does."""
    names = _local_models(monkeypatch, client, admin_headers, [
        {"name": "qwen3.6:27b", "capabilities": "completion"},
        {"name": "nomic-embed-text:latest", "capabilities": "embedding"},
    ])
    assert names == ["qwen3.6:27b"]
