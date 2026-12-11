"""Install ergonomics: feature auto-detection and endpoint normalization.

These cover the "a bare clone should just work" contract - a missing
dependency turns one feature off, it does not break the bot.
"""


import pytest

import config as config_module
from providers import normalize_base_url
from rag_memory import _extract_embeddings


def test_auto_follows_detection(monkeypatch):
    monkeypatch.delenv("ENABLE_THING", raising=False)
    assert config_module._feature_env("ENABLE_THING", lambda: True) is True
    assert config_module._feature_env("ENABLE_THING", lambda: False) is False


def test_auto_records_a_reason(monkeypatch):
    monkeypatch.delenv("ENABLE_THING", raising=False)
    config_module._feature_env("ENABLE_THING", lambda: False, needs="ffmpeg")
    assert "ffmpeg" in config_module.FEATURE_REASONS["ENABLE_THING"]


@pytest.mark.parametrize(
    "given,path,expected",
    [
        ("http://localhost:11434", "", "http://localhost:11434"),
        ("https://api.openai.com", "", "https://api.openai.com"),
        ("http://localhost:11434/", "", "http://localhost:11434/"),
        ("https://openrouter.ai/api/v1", "", "https://openrouter.ai/api/v1"),
        ("https://example.com/v2", "", "https://example.com/v2"),
        ("https://example.com/v2?opaque=a%2Fb#fragment", "", "https://example.com/v2?opaque=a%2Fb#fragment"),
        ("http://localhost:11434", "models", "http://localhost:11434/models"),
        ("http://localhost:11434/", "chat/completions", "http://localhost:11434/chat/completions"),
        ("https://example.com/v2?opaque=a%2Fb#fragment", "models", "https://example.com/v2/models?opaque=a%2Fb#fragment"),
        ("HTTPS://Example.COM/v2/?opaque=a%2Fb#fragment", "chat/completions", "HTTPS://Example.COM/v2/chat/completions?opaque=a%2Fb#fragment"),
        ("https://example.com/v2#fragment?literal", "models", "https://example.com/v2/models#fragment?literal"),
        ("https://example.com/v2?#", "models", "https://example.com/v2/models?#"),
        ("", "", None),
    ],
)
def test_base_url_normalization(given, path, expected):
    if expected is None:
        with pytest.raises(ValueError, match="base_url"):
            normalize_base_url(given, path)
    else:
        assert normalize_base_url(given, path) == expected


def test_embedding_response_shapes():
    """Ollama and OpenAI disagree on the wrapper; both must parse."""
    assert _extract_embeddings({"embeddings": [[1.0, 2.0]]}) == [[1.0, 2.0]]
    assert _extract_embeddings({"embedding": [1.0]}) == [[1.0]]
    assert _extract_embeddings({"data": [{"embedding": [3.0]}, {"embedding": [4.0]}]}) == [
        [3.0],
        [4.0],
    ]
    assert _extract_embeddings({"data": []}) == []
    assert _extract_embeddings({}) == []
    assert _extract_embeddings(None) == []


@pytest.mark.parametrize("raw,expected", [(None, None), ("", None), ("  ", None), ("1536", 1536)])
def test_request_dimensions_are_absent_unless_configured(monkeypatch, raw, expected):
    if raw is None:
        monkeypatch.delenv("DAME_CURIE_EMBED_REQUEST_DIMENSIONS", raising=False)
    else:
        monkeypatch.setenv("DAME_CURIE_EMBED_REQUEST_DIMENSIONS", raw)
    assert config_module._optional_dimensions_env(
        "DAME_CURIE_EMBED_REQUEST_DIMENSIONS", 1536
    ) == expected


@pytest.mark.parametrize("raw,expected", [(None, 0.35), ("", 0.35), ("0.2", 0.2), ("0", 0.0), ("1", 1.0)])
def test_similarity_cut_off_reads_bot_env(monkeypatch, raw, expected):
    if raw is None:
        monkeypatch.delenv("DAME_CURIE_RAG_FACT_MIN_SIMILARITY", raising=False)
    else:
        monkeypatch.setenv("DAME_CURIE_RAG_FACT_MIN_SIMILARITY", raw)
    assert config_module._similarity_env("DAME_CURIE_RAG_FACT_MIN_SIMILARITY", 0.35) == expected


@pytest.mark.parametrize("raw", ["1.2", "-0.1", "nan", "inf", "high"])
def test_a_bad_similarity_cut_off_stops_startup(monkeypatch, raw):
    monkeypatch.setenv("DAME_CURIE_RAG_WEB_MIN_SIMILARITY", raw)
    with pytest.raises(ValueError) as error:
        config_module._similarity_env("DAME_CURIE_RAG_WEB_MIN_SIMILARITY", 0.40)
    assert str(error.value) == (
        f"DAME_CURIE_RAG_WEB_MIN_SIMILARITY={raw!r} must be a number from 0 to 1"
    )


def test_superscript_digits_are_refused_with_their_name(monkeypatch):
    monkeypatch.setenv("DAME_CURIE_EMBED_REQUEST_DIMENSIONS", "\u00b2")
    with pytest.raises(ValueError, match="DAME_CURIE_EMBED_REQUEST_DIMENSIONS='\u00b2' must be blank"):
        config_module._optional_dimensions_env("DAME_CURIE_EMBED_REQUEST_DIMENSIONS", 2)
