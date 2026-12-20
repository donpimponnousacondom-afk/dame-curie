import asyncio
import json

import pytest

import rag_memory as rag


CONTEXT_ERROR = {"error": "the input length exceeds the context length"}
VECTOR = [1.0, 0.0, 0.0, 0.0]


class Reply:
    def __init__(self, payload=None, status=200):
        self.payload = {"embeddings": [VECTOR]} if payload is None else payload
        self.status = status

    async def __aenter__(self):
        return self

    async def __aexit__(self, *args):
        return None

    async def json(self):
        if isinstance(self.payload, BaseException):
            raise self.payload
        return self.payload


class Transport:
    def __init__(self):
        self.calls = []
        self.opened = 0
        self.respond = lambda text: Reply()

    async def __aenter__(self):
        self.opened += 1
        return self

    async def __aexit__(self, *args):
        return None

    def post(self, url, **kwargs):
        self.calls.append((url, kwargs))
        return self.respond(kwargs["json"]["input"])


@pytest.fixture
def transport(monkeypatch):
    result = Transport()
    monkeypatch.setattr(rag.aiohttp, "ClientSession", lambda: result)
    return result


@pytest.fixture
def memory(tmp_path, monkeypatch, transport):
    monkeypatch.setattr("config.Config.EMBED_DIM", len(VECTOR))
    monkeypatch.setattr("config.Config.EMBED_MODEL", "synthetic-embedding-model")
    monkeypatch.setattr("config.Config.EMBED_BASE_URL", "http://embedding.invalid/api/embed")
    monkeypatch.setattr("config.Config.EMBED_API_KEY", "")
    monkeypatch.setattr("config.Config.ENABLE_RAG", True)
    manager = rag.RAGMemoryManager(str(tmp_path))
    yield manager
    manager._db.close()


@pytest.mark.parametrize(
    "text",
    [
        "__IMAGE_B64__QUJDRA==__END_IMAGE_B64__",
        "__AUDIO_B64__QUJDRA==__END_AUDIO_B64__",
        "__IMAGE_B64__QUJDRA",
        "__AUDIO_B64__QUJD\nRA",
        "__IMAGE_B64__",
        "data:image/svg+xml;base64,PHN2Zz4=",
        "data:audio/wav;base64,UklGRg==",
    ],
)
def test_pure_binary_inputs_open_no_http_session(memory, transport, text):
    assert asyncio.run(memory._embed(text)) is None
    assert transport.calls == []
    assert transport.opened == 0
    assert memory._db.execute("SELECT COUNT(*) FROM embed_cache").fetchone()[0] == 0


def test_query_uses_projection_before_chunking(memory, transport):
    text = "Useful query. __IMAGE_B64__" + "A" * 6904
    assert asyncio.run(memory._embed_for_query(text)) is not None
    assert [call[1]["json"]["input"] for call in transport.calls] == ["Useful query."]


def test_partial_success_is_not_cached_when_later_chunk_cannot_fit(memory, transport):
    text = "a" * 6000 + "b" * 6000
    transport.respond = lambda chunk: Reply(CONTEXT_ERROR, 400) if "b" in chunk else Reply()
    assert asyncio.run(memory._embed(text)) is None
    assert transport.calls[0][1]["json"]["input"] == "a" * 6000
    assert memory._db.execute("SELECT COUNT(*) FROM embed_cache").fetchone()[0] == 0
    assert memory._embed_endpoint_down_until == 0.0


@pytest.mark.parametrize(
    "payload",
    [
        {"error": "another input error"},
        ["the input length exceeds the context length"],
        "the input length exceeds the context length",
        json.JSONDecodeError("invalid JSON", "invalid", 0),
    ],
)
@pytest.mark.parametrize("status", [301, 302, 303, 307, 308, 400])
def test_unrecognized_400_does_not_trigger_split_retries(memory, transport, payload, status):
    transport.respond = lambda chunk: Reply(payload, status)
    assert asyncio.run(memory._embed("Synthetic text.")) is None
    assert len(transport.calls) == 1
    assert transport.calls[0][1]["allow_redirects"] is False
    # A redirect pauses the endpoint; a 400 refuses only this input.
    if status == 400:
        assert memory._embed_endpoint_down_until == 0.0
    else:
        assert memory._embed_endpoint_down_until > 0.0
    assert memory._db.execute("SELECT COUNT(*) FROM embed_cache").fetchone()[0] == 0
