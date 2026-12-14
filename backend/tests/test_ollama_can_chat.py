"""self_check.ollama_can_chat: which of Ollama's models a picker may offer (since 1.8.3).

Each backend's model route carried its own copy of this rule (2026-12-11);
here it is one. Ollama's `capabilities` decide when the field is there; on an
older Ollama, which sends none, the name decides.
"""
from az_core.self_check import ollama_can_chat


def test_a_model_that_completes_can_chat():
    assert ollama_can_chat({"name": "qwen3.6:27b", "capabilities": ["completion", "tools"]})


def test_a_model_that_only_embeds_cannot_whatever_its_name():
    assert not ollama_can_chat({"name": "nomic-embed-text:latest", "capabilities": ["embedding"]})
    assert not ollama_can_chat({"name": "bge-m3:latest", "capabilities": ["embedding"]})


def test_the_field_decides_over_the_name():
    assert ollama_can_chat({"name": "embedded-chat:7b", "capabilities": ["completion"]})


def test_an_older_ollama_is_read_by_name():
    assert ollama_can_chat({"name": "qwen2.5:7b"})
    assert not ollama_can_chat({"name": "mxbai-embed-large:latest"})


def test_a_field_that_is_not_a_list_reads_as_no_field():
    assert ollama_can_chat({"name": "qwen3.6:27b", "capabilities": "completion"})
    assert not ollama_can_chat({"name": "nomic-embed-text:latest", "capabilities": "embedding"})


def test_a_model_with_no_name_and_no_field_stays():
    assert ollama_can_chat({})
