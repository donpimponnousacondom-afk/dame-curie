"""Change only synthetic provider files. Inspect the requests at offline transport boundaries."""

import asyncio
import base64
import json
import os
import wave
from collections.abc import Iterator
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, Mock

import pytest

import bot as app
from error_reporting import redact_sensitive_text
from provider_reload import apply_provider_reload, provider_round
from rag_memory import QUERY_VECTOR_OVERRIDE, RAGMemoryManager
from test_hd_image_config import PNG
from test_message_updates import _message as discord_message
from test_prompt_tiers import _Memory, _bot, _message, _prompt
from test_provider_reload import _attach_transport, _baseline_text, _make_bot, _settings
from test_rag_backend import Reply, insert, install_transport, vector
from test_video_media import tone_clip as tone_clip
from tool_schemas import build_openai_tools

OFF = dict.fromkeys(
    ("ENABLE_TTS", "ENABLE_TTS_VC", "ENABLE_RAG", "ENABLE_IMAGE_GEN"), "false"
)
IMAGES = {
    "ENABLE_IMAGE_GEN": "true",
    "IMAGE_GEN_BASE_URL": "https://images.example.test/v1",
    "IMAGE_GEN_API_KEY": "synthetic-image-rotation",
    "IMAGE_GEN_MODELS": '{"first":"draft","second":"final"}',
    "IMAGE_GEN_MODEL": "second",
    "IMAGE_GEN_FEATURES": '{"second":["svg"]}',
    "IMAGE_GEN_QUALITY": "high",
    "IMAGE_GEN_TIMEOUT": "88",
    "IMAGE_GEN_EXTRA_BODY": '{"seed":0,"provider":{"only":["example"],"allow_fallbacks":false}}',
}
SPEECH = {
    "ENABLE_TTS": "true",
    "ENABLE_TTS_VC": "true",
    "TTS_ENGINE": "fish",
    "FISH_API_KEY": "synthetic-speech-rotation",
    "TTS_FISH_MODEL": "voice-model",
    "TTS_FISH_REFERENCE_ID": "speaker-a",
}
ASR = {
    "ASR_RIVA_LANGUAGE": "es-ES",
    "ASR_RIVA_FUNCTION_ID": "listen",
    "NVIDIA_API_KEY": "synthetic-listen-key",
}
EMBED = {
    "ENABLE_RAG": "true",
    "DAME_CURIE_EMBED_BASE_URL": "https://vectors.example.test/v1",
    "DAME_CURIE_EMBED_API_KEY": "synthetic-vector-rotation",
    "DAME_CURIE_EMBED_MODEL": "vectors-a",
    "DAME_CURIE_EMBED_DIM": "8",
}


@pytest.fixture
def queen(tmp_path: Path) -> Iterator[app.DameCurieBot]:
    """Use real startup tool registration and memory without starting any clients or workers."""
    bot = _make_bot(tmp_path, settings=_settings(**OFF), text=_baseline_text(**OFF))
    bot.tools = {}
    bot.plugin_manager = Mock()
    bot._setup_tools()
    bot.memory = RAGMemoryManager(str(tmp_path))
    try:
        yield bot
    finally:
        bot.memory._db.close()


def _edit(queen: app.DameCurieBot, **values: str) -> None:
    """Replace the entire file so that deleted settings also participate in each reload."""
    path = queen._provider_reload.path
    replacement = path.with_suffix(".next")
    replacement.write_text(_baseline_text(**(OFF | values)), encoding="utf-8")
    replacement.replace(path)


def test_image_and_voice_switches_preserve_tool_order_and_plugins(
    queen: app.DameCurieBot,
) -> None:
    """The model sees the same catalog as a fresh process. Stateful tools stay alive."""
    queen.tools["synthetic-plugin"] = object()
    original = queen.tools.copy()
    chat = queen.ai_provider
    _edit(queen, **IMAGES, **SPEECH)
    assert apply_provider_reload(queen)
    assert queen.ai_provider is chat
    assert not queen._retired_providers
    names = list(original)
    names.insert(0, "image_generator")
    names.insert(names.index("typing") + 1, "tts")
    assert list(queen.tools) == names
    for name, tool in original.items():
        assert queen.tools[name] is tool
    schema = build_openai_tools(queen.tools, allowed_names={"image_generator"})[0][
        "function"
    ]
    props = schema["parameters"]["properties"]
    assert props["output_format"]["enum"] == ["svg"]
    assert not {"model", "quality"}.intersection(props)
    _edit(queen, **(IMAGES | {"IMAGE_GEN_MODEL": "first"}))
    assert apply_provider_reload(queen)
    assert "tts" not in queen.tools
    schema = build_openai_tools(queen.tools, allowed_names={"image_generator"})[0][
        "function"
    ]
    assert "output_format" not in schema["parameters"]["properties"]
    _edit(queen)
    assert apply_provider_reload(queen)
    assert list(queen.tools.items()) == list(original.items())
    queen.plugin_manager.load_plugins.assert_called_once_with()


@pytest.fixture
def image_http(monkeypatch: pytest.MonkeyPatch) -> MagicMock:
    """Stop only at HTTP and final delivery. Run the real schema and payload code."""
    session = MagicMock()
    response = session.post.return_value.__aenter__.return_value
    response.status = 200
    response.text = AsyncMock(
        return_value=json.dumps(
            {"data": [{"b64_json": base64.b64encode(PNG).decode()}]}
        )
    )
    monkeypatch.setattr(
        "bot_tools._get_shared_session", AsyncMock(return_value=session)
    )
    monkeypatch.setattr(
        "bot_tools.ImageGeneratorTool._deliver_generated_image",
        AsyncMock(return_value="saved"),
    )
    return session


def test_image_endpoint_reload(queen: app.DameCurieBot, image_http: MagicMock) -> None:
    """Keep the original profile during a reply. Apply a complete endpoint edit at idle."""
    _edit(queen, **IMAGES)
    assert apply_provider_reload(queen)
    image = queen.tools["image_generator"]
    message = SimpleNamespace(attachments=[])
    updated = IMAGES | {
        "IMAGE_GEN_BASE_URL": "https://second.example.test/v1",
        "IMAGE_GEN_API_KEY": "",
        "IMAGE_GEN_MODEL": "first",
        "IMAGE_GEN_TIMEOUT": "42",
        "IMAGE_GEN_EXTRA_BODY": '{"options":{"flag":true}}',
    }
    del updated["IMAGE_GEN_QUALITY"]

    async def request() -> None:
        """Stage a replacement between tool rounds while the previous reply is still active."""
        async with provider_round(queen):
            _edit(queen, **updated)
            assert not apply_provider_reload(queen)
            assert queen._provider_reload.status == "pending idle"
            assert await image.execute(message, prompt="sun") == "saved"
        assert apply_provider_reload(queen)
        assert await image.execute(message, prompt="moon") == "saved"

    asyncio.run(request())
    first, second = image_http.post.call_args_list
    assert first.args == ("https://images.example.test/v1/images/generations",)
    assert first.kwargs["headers"] == {
        "Authorization": "Bearer synthetic-image-rotation",
        "Content-Type": "application/json",
    }
    assert first.kwargs["timeout"].total == 88
    assert first.kwargs["json"] == {
        "model": "second",
        "prompt": "sun",
        "quality": "high",
        "seed": 0,
        "provider": {"only": ["example"], "allow_fallbacks": False},
    }
    assert second.args == ("https://second.example.test/v1/images/generations",)
    assert second.kwargs["headers"] == {"Content-Type": "application/json"}
    assert second.kwargs["timeout"].total == 42
    assert second.kwargs["json"] == {
        "model": "first",
        "prompt": "moon",
        "options": {"flag": True},
    }


def test_type_only_changes_and_explicit_blank_reach_http(
    queen: app.DameCurieBot,
    image_http: MagicMock,
) -> None:
    """Python equality must not suppress a JSON type change or a blank operator value."""
    session = image_http
    message = SimpleNamespace(attachments=[])
    updated = IMAGES.copy()
    del updated["IMAGE_GEN_QUALITY"]
    for flag in (True, 1, 1.0):
        updated["IMAGE_GEN_EXTRA_BODY"] = json.dumps({"options": {"flag": flag}})
        _edit(queen, **updated)
        assert apply_provider_reload(queen)
        assert (
            asyncio.run(queen.tools["image_generator"].execute(message, prompt="moon"))
            == "saved"
        )
        assert type(session.post.call_args.kwargs["json"]["options"]["flag"]) is type(
            flag
        )
    _edit(queen, **updated, IMAGE_GEN_QUALITY="")
    assert apply_provider_reload(queen)
    assert (
        asyncio.run(queen.tools["image_generator"].execute(message, prompt="moon"))
        == "saved"
    )
    assert session.post.call_args.kwargs["json"]["quality"] == ""


@pytest.mark.parametrize(
    ("field", "invalid"),
    [
        ("IMAGE_GEN_QUALITY", "high"),
        ("IMAGE_GEN_FEATURES", '{"third":["gif"]}'),
        ("IMAGE_GEN_MODELS", "{"),
        ("IMAGE_GEN_PROTOCOL", "unsupported"),
        ("IMAGE_GEN_MODEL", "missing"),
        ("IMAGE_GEN_TIMEOUT", "bad"),
        ("IMAGE_GEN_BASE_URL", "https://bad.example.test:secret"),
        ("DAME_CURIE_EMBED_REQUEST_DIMENSIONS", "16"),
        ("DAME_CURIE_EMBED_DIM", "invalid"),
        ("DAME_CURIE_RAG_MESSAGE_MIN_SIMILARITY", "nan"),
        ("DAME_CURIE_RAG_QUERY_TIMEOUT_SECONDS", "nan"),
        ("DAME_CURIE_EMBED_BASE_URL", "https://bad.example.test:secret"),
        ("DAME_CURIE_EMBED_MODEL", ""),
        ("TTS_ENGINE", "gtts"),
        ("ASR_RIVA_FUNCTION_ID", ""),
        ("ASR_RIVA_LANGUAGE", ""),
        ("TTS_FISH_REFERENCE_ID", ""),
        ("ENABLE_AUDIO_INPUT", "typo"),
        ("RAG_WEB_STORE_ENABLED", "typo"),
        ("DAME_CURIE_CUSTOM_TOOL_CALLS", "typo"),
    ],
)
def test_bad_edit_cancels_pending_version_and_preserves_every_profile(
    queen: app.DameCurieBot,
    field: str,
    invalid: str,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A bad file must never let a previous pending edit apply. Report only the cause."""
    pending = IMAGES | EMBED | SPEECH | ASR | {"OPENAI_MODEL": "chat-b"}
    original = queen.config
    chat = queen.ai_provider
    backend = queen.memory.embedding_backend
    queen._replying_channels.add(9)
    _edit(queen, **pending)
    assert not apply_provider_reload(queen)
    assert queen._provider_reload.status == "pending idle"
    broken = pending | {field: invalid, "OPENAI_API_KEY": "synthetic-rejected-value"}
    if field == "IMAGE_GEN_QUALITY":
        broken["IMAGE_GEN_EXTRA_BODY"] = '{"quality":"low"}'
    _edit(queen, **broken)
    queen._replying_channels.clear()
    assert not apply_provider_reload(queen)
    assert not apply_provider_reload(queen)
    assert queen._provider_reload.status == "rejected"
    assert queen.config is original and queen.ai_provider is chat
    assert queen.memory.embedding_backend == backend
    assert "image_generator" not in queen.tools and "tts" not in queen.tools
    prompt = _bot(_Memory())
    prompt._provider_reload = queen._provider_reload
    report = _prompt(prompt)
    assert (
        field in report
        and field in caplog.text
        and field in queen._provider_reload.describe()
    )
    assert (
        "synthetic-rejected-value"
        not in caplog.text + report + queen._provider_reload.describe()
    )
    _edit(queen, **pending)
    assert apply_provider_reload(queen)
    assert queen._provider_reload.generation == 2
    assert queen.config.OPENAI_MODEL == "chat-b"
    assert "provider reload failed" not in _prompt(prompt)
    for name, value in pending.items():
        if name.endswith("_API_KEY"):
            assert value not in redact_sensitive_text(value)


def test_embedding_write_finishes_before_switch(
    queen: app.DameCurieBot,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Do not interrupt a queued write or relabel its vector after the call."""
    _edit(queen, **EMBED)
    assert apply_provider_reload(queen)
    db = queen.memory
    insert(db)
    text = "a durable synthetic fact"
    original = db.embedding_backend
    entered, finish = asyncio.Event(), asyncio.Event()

    async def pause() -> dict:
        """Leave the response in flight while an edit is detected."""
        entered.set()
        await finish.wait()
        return {"embedding": vector()}

    reply = Reply({})
    monkeypatch.setattr(reply, "json", pause)
    http = install_transport(monkeypatch, reply)

    async def writing() -> None:
        """Switch off while the old backfill is running."""
        job = asyncio.create_task(db.backfill_embeddings())
        await asyncio.wait_for(entered.wait(), 2)
        _edit(queen)
        assert not apply_provider_reload(queen)
        assert queen._provider_reload.status == "pending idle"
        assert db.embedding_backend == original
        finish.set()
        assert (await job)["embedded"] == 1
        assert db.embedding_status()["embedded"] == 1
        assert apply_provider_reload(queen)
        assert not db.embeddings_enabled()
        assert await db._embed_for_query("new query") is None
        row = db._db.execute(
            "SELECT content, embedding_backend FROM vectors WHERE id='fact'"
        ).fetchone()
        assert tuple(row) == (text, original)

    asyncio.run(writing())
    (first,) = http.calls
    assert first[0] == "https://vectors.example.test/v1/embeddings"
    assert first[1]["json"] == {"input": text, "model": "vectors-a"}
    assert first[1]["headers"] == {"Authorization": "Bearer synthetic-vector-rotation"}


def test_equal_width_models_keep_vectors_separate(
    queen: app.DameCurieBot,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Refuse the old vector in SQLite, the warm store and an inherited context after the switch."""
    _edit(queen, **EMBED)
    assert apply_provider_reload(queen)
    db = queen.memory
    insert(db)
    text = "a durable synthetic fact"
    original = db.embedding_backend
    http = install_transport(
        monkeypatch, Reply({"embedding": vector()}), Reply({"embedding": vector(8, 1)})
    )
    replacement = EMBED | {
        "DAME_CURIE_EMBED_MODEL": "vectors-b",
        "DAME_CURIE_EMBED_BASE_URL": "https://new.example.test/v1",
        "DAME_CURIE_EMBED_REQUEST_DIMENSIONS": "8",
        "DAME_CURIE_EMBED_API_KEY": "synthetic-new-credential",
        "DAME_CURIE_EMBED_HTTP_TIMEOUT_SECONDS": "39",
    }

    async def swap() -> None:
        """Require one old write and one isolated new vector for the same text."""
        assert (await db.backfill_embeddings())["embedded"] == 1
        _edit(queen, **replacement)
        previous = db.cached_embedding(text)
        queen._store_warm_query_vector(("123", "456"), previous, 1.0)
        queen._warm_refresh_failures = {"old": "old endpoint"}
        assert apply_provider_reload(queen)
        assert not queen._warm_query_vectors and not queen._warm_refresh_failures
        assert db.embedding_backend != original
        assert db.cached_embedding(text) is None
        assert db.embedding_status()["stale"] == 1
        assert (await db.backfill_embeddings())["embedded"] == 1
        token = QUERY_VECTOR_OVERRIDE.set((text, previous, original))
        try:
            assert (await db._embed_for_query(text))[1] == 1
        finally:
            QUERY_VECTOR_OVERRIDE.reset(token)
        assert await queen._prepare_turn_query_vector(_message(), text) is None
        assert queen._warm_query_vectors[("123", "456")][0][1] == 1

    asyncio.run(swap())
    _, second = http.calls
    assert second[0] == "https://new.example.test/v1/embeddings"
    assert second[1]["json"] == {"input": text, "model": "vectors-b", "dimensions": 8}
    assert second[1]["headers"] == {"Authorization": "Bearer synthetic-new-credential"}
    assert second[1]["timeout"].total == 39


def test_credential_rotation_and_dimension_change(
    queen: app.DameCurieBot,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A key rotation keeps the cache. A new vector width also changes the SQL check."""
    _edit(queen, **EMBED, DAME_CURIE_EMBED_REQUEST_DIMENSIONS="8")
    assert apply_provider_reload(queen)
    db = queen.memory
    insert(db)
    text = "a durable synthetic fact"
    http = install_transport(
        monkeypatch,
        Reply({"embedding": vector(8, 1)}),
        Reply({"embedding": vector(16)}),
    )
    replacement = EMBED | {"DAME_CURIE_EMBED_REQUEST_DIMENSIONS": "8"}

    async def rotate() -> None:
        """Verify that a working key can immediately recover a failed endpoint."""
        assert (await db.backfill_embeddings())["embedded"] == 1
        assert db.embedding_status()["embedded"] == 1
        backend = db.embedding_backend
        queen._store_warm_query_vector(("123", "456"), db.cached_embedding(text), 1.0)
        db._embed_endpoint_down_until = float("inf")
        db._query_embed_disabled_until = float("inf")
        replacement["DAME_CURIE_EMBED_API_KEY"] = ""
        _edit(queen, **replacement)
        assert apply_provider_reload(queen)
        assert db.embedding_backend == backend
        assert db.cached_embedding(text)[1] == 1 and queen._warm_query_vectors
        assert not db._embed_endpoint_paused() and not db._query_embed_disabled_until
        replacement.update(
            DAME_CURIE_EMBED_DIM="16", DAME_CURIE_EMBED_REQUEST_DIMENSIONS=""
        )
        _edit(queen, **replacement)
        assert apply_provider_reload(queen)
        assert (await db.backfill_embeddings())["embedded"] == 1
        valid = db._db.execute(
            "SELECT embedding_valid(embedding) FROM vectors WHERE id='fact'"
        ).fetchone()[0]
        assert valid == 1
        assert db.embedding_status()["embedded"] == 1

    asyncio.run(rotate())
    first, second = http.calls
    assert first[1]["json"]["dimensions"] == 8
    assert second[1]["json"] == {"input": text, "model": "vectors-a"}
    assert second[1]["headers"] == {}


def test_voice_speech_uses_the_current_profile(
    queen: app.DameCurieBot,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The voice channel path uses the selected Fish model and omits the absent format."""
    _edit(queen, **SPEECH)
    assert apply_provider_reload(queen)
    session = MagicMock()
    response = session.post.return_value.__aenter__.return_value
    response.status = 200
    response.read = AsyncMock(return_value=b"synthetic" * 10)
    monkeypatch.setattr(
        "bot_tools._get_shared_session", AsyncMock(return_value=session)
    )
    wav = tmp_path / "reply.wav"
    wav.touch()
    ffmpeg = SimpleNamespace(
        communicate=AsyncMock(return_value=(b"", b"")), returncode=0
    )
    monkeypatch.setattr(
        app.asyncio, "create_subprocess_exec", AsyncMock(return_value=ffmpeg)
    )
    asyncio.run(app._synthesize_tts_wav("hello", str(wav), queen.config))
    request = session.post.call_args
    assert request.args == ("https://api.ppq.ai/v1/audio/speech",)
    assert (
        request.kwargs["headers"]["Authorization"] == "Bearer synthetic-speech-rotation"
    )
    assert request.kwargs["json"] == {
        "model": "voice-model",
        "voice": "speaker-a",
        "input": "hello",
    }


def test_chat_speech_reloads_the_voice_and_format(
    queen: app.DameCurieBot,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Verify the tool request and propagate a refusal without a second route."""
    _edit(queen, **SPEECH)
    assert apply_provider_reload(queen)
    tool = queen.tools["tts"]
    session = MagicMock()
    response = session.post.return_value.__aenter__.return_value
    monkeypatch.setattr(
        "bot_tools._get_shared_session", AsyncMock(return_value=session)
    )
    updated = SPEECH | {
        "TTS_FISH_MODEL": "voice-model-b",
        "TTS_FISH_REFERENCE_ID": "speaker-b",
        "TTS_FISH_FORMAT": "wav",
        "FISH_API_KEY": "synthetic-next-key",
    }
    _edit(queen, **updated)
    assert apply_provider_reload(queen)
    response.status = 401
    response.text = AsyncMock(return_value="synthetic refusal")
    with pytest.raises(RuntimeError, match="401"):
        asyncio.run(tool.execute(SimpleNamespace(), text="again"))
    request = session.post.call_args
    assert request.kwargs["headers"]["Authorization"] == "Bearer synthetic-next-key"
    assert request.kwargs["json"] == {
        "model": "voice-model-b",
        "voice": "speaker-b",
        "input": "again",
        "response_format": "wav",
    }


def test_unknown_engine_cannot_silently_disable_auto_speech(
    queen: app.DameCurieBot,
) -> None:
    """Keep the working engine and the existing tool after a spelling error."""
    automatic = SPEECH | {"ENABLE_TTS": "auto", "ENABLE_TTS_VC": "auto"}
    _edit(queen, **automatic)
    assert apply_provider_reload(queen)
    tool = queen.tools["tts"]
    _edit(queen, **(automatic | {"TTS_ENGINE": "fsih"}))
    assert not apply_provider_reload(queen)
    assert "TTS_ENGINE" in queen._provider_reload.error
    assert queen.config.TTS_ENGINE == "fish" and queen.tools["tts"] is tool


def test_asr_reloads_without_a_speech_synthesizer(
    queen: app.DameCurieBot,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Pass the new key, function and language to Riva while both TTS modes stay off."""
    from grpc import RpcError

    _edit(queen, **ASR, ENABLE_TTS="auto", ENABLE_TTS_VC="auto")
    assert apply_provider_reload(queen)
    assert "tts" not in queen.tools and not queen.config.ENABLE_TTS_VC
    wav = tmp_path / "input.wav"
    with wave.open(str(wav), "wb") as stream:
        stream.setparams((1, 2, 48000, 0, "NONE", "NONE"))
        stream.writeframes(b"\0\0")
    service = MagicMock()
    service.return_value.offline_recognize.return_value.results = []
    monkeypatch.setattr(app, "_riva_asr_service_cached", service)
    assert asyncio.run(app._transcribe_vc_wav(str(wav), queen.config)) == ""
    service.assert_called_once_with("synthetic-listen-key", "listen")
    assert (
        service.return_value.offline_recognize.call_args.args[1].language_code
        == "es-ES"
    )
    service.return_value.offline_recognize.side_effect = RpcError("key revoked")
    with pytest.raises(RuntimeError, match="key revoked"):
        asyncio.run(app._transcribe_vc_wav(str(wav), queen.config))


def test_media_input_and_tool_protocol_switches_keep_operator_controls(
    queen: app.DameCurieBot,
) -> None:
    """Switch capabilities on the existing provider without altering the process or a control override."""
    provider = queen.ai_provider
    before = os.environ.get("ENABLE_AUDIO_INPUT")
    _edit(
        queen,
        ENABLE_IMAGE_INPUT="false",
        ENABLE_VIDEO_INPUT="false",
        ENABLE_AUDIO_INPUT="false",
        DAME_CURIE_CUSTOM_TOOL_CALLS="true",
        DISCORD_TOKEN="unused",
    )
    assert apply_provider_reload(queen)
    assert queen.ai_provider is provider
    assert not provider.enable_audio_input
    assert not queen.config.ENABLE_IMAGE_INPUT and not queen.config.ENABLE_VIDEO_INPUT
    assert queen.config.CUSTOM_TOOL_CALLS and queen.config.DISCORD_TOKEN != "unused"
    assert os.environ.get("ENABLE_AUDIO_INPUT") == before
    queen._control["process_audio"] = False
    _edit(queen, ENABLE_AUDIO_INPUT="true")
    assert apply_provider_reload(queen)
    assert not provider.enable_audio_input and not queen.config.CUSTOM_TOOL_CALLS


def test_audio_follows_environment_until_control_override(
    queen: app.DameCurieBot, tmp_path: Path
) -> None:
    """Load real controls before each request. An absent override follows the current environment."""
    queen.config.DATA_DIR = tmp_path
    queen._ai_concurrency = 2
    controls = tmp_path / "bot_control.json"
    queen._load_control(force=True)
    _edit(queen, ENABLE_AUDIO_INPUT="false")
    assert apply_provider_reload(queen)
    provider = _attach_transport(queen.ai_provider)
    for control, expected in (
        ({}, False),
        ({"process_audio": True}, True),
        (
            {"process_audio": True, "audio_input_disabled_models": [provider.model]},
            False,
        ),
        ({"process_audio": False}, False),
        ({}, False),
    ):
        controls.write_text(json.dumps(control))
        queen._load_control(force=True)
        asyncio.run(
            provider.generate_chat_completion(
                [{"role": "user", "content": "voice memo"}],
                media=[{"b64": "QUJD", "mime_type": "audio/wav"}],
            )
        )
        parts = [
            {"type": "text", "text": "voice memo"},
            {"type": "input_audio", "input_audio": {"data": "QUJD", "format": "wav"}},
        ]
        assert provider._session.payloads[-1]["messages"] == [
            {"role": "user", "content": parts if expected else "voice memo"}
        ]
        assert app.audio_input_enabled(queen) is expected
    _edit(queen, ENABLE_AUDIO_INPUT="true")
    assert apply_provider_reload(queen)
    assert queen.ai_provider is provider and provider.enable_audio_input


def test_quality_only_edit_changes_the_next_image_edit(
    queen: app.DameCurieBot,
    image_http: MagicMock,
) -> None:
    """Changing low to high must affect an existing tool without rebuilding the chat client."""
    _edit(queen, **(IMAGES | {"IMAGE_GEN_QUALITY": "low"}))
    assert apply_provider_reload(queen)
    chat, tools = queen.ai_provider, queen.tools
    image = tools["image_generator"]
    data = f"data:image/png;base64,{base64.b64encode(PNG).decode()}"
    message = SimpleNamespace(attachments=[])
    assert asyncio.run(image.execute(message, prompt="sun", image=data)) == "saved"
    _edit(queen, **IMAGES)
    assert apply_provider_reload(queen)
    assert queen.ai_provider is chat and queen.tools is tools
    assert asyncio.run(image.execute(message, prompt="sun", image=data)) == "saved"
    low, high = image_http.post.call_args_list
    assert low.args == high.args == ("https://images.example.test/v1/images/edits",)
    assert low.kwargs["json"]["quality"] == "low"
    assert high.kwargs["json"] == low.kwargs["json"] | {"quality": "high"}
    assert high.kwargs["json"]["images"] == [{"image_url": data}]
    assert not apply_provider_reload(queen)
    assert queen._provider_reload.generation == 3


def test_embedding_gate_tracks_admission_and_cancellation(
    queen: app.DameCurieBot,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Unrelated settings can change during an embed. Cancelling a queued write releases its gate."""
    _edit(queen, **EMBED)
    assert apply_provider_reload(queen)
    db = queen.memory
    http = install_transport(monkeypatch)
    insert(db)

    async def queued() -> None:
        """Hold the lane to observe the gap before the write starts and during the wait."""
        async with db._embed_semaphore:
            write = db._spawn(db._embed_and_store("fact", "a durable synthetic fact"))
            assert write is not None
            _edit(queen, **EMBED, **IMAGES)
            assert apply_provider_reload(queen)
            _edit(queen, **IMAGES)
            assert not apply_provider_reload(queen)
            await asyncio.sleep(0)
            assert not apply_provider_reload(queen)
            write.cancel()
            with pytest.raises(asyncio.CancelledError):
                await write
            assert apply_provider_reload(queen)
            assert not db.embeddings_enabled()

    asyncio.run(queued())
    assert not http.calls


def test_prompt_uses_reloaded_recall_thresholds(queen: app.DameCurieBot) -> None:
    """Observe the parameters passed into each memory tier after editing the cut-offs."""
    _edit(
        queen,
        **EMBED,
        DAME_CURIE_RAG_FACT_MIN_SIMILARITY="0.11",
        DAME_CURIE_RAG_MESSAGE_MIN_SIMILARITY="0.22",
        DAME_CURIE_RAG_WEB_MIN_SIMILARITY="0.33",
        DAME_CURIE_RAG_NEGATIVE_SIMILARITY="0.44",
    )
    assert apply_provider_reload(queen)
    memory = _Memory()
    memory.rag_search = AsyncMock(return_value=[])
    memory.recall_web_results = AsyncMock(return_value=[])
    prompt = _bot(memory, {"long_term_memory_enabled": True})
    prompt.config = queen.config
    _prompt(prompt)
    assert [
        call.kwargs["min_similarity"] for call in memory.rag_search.await_args_list
    ] == [0.11, 0.22]
    assert memory.recall_web_results.await_args.kwargs["min_similarity"] == 0.33
    assert queen.memory._embedding_config.RAG_NEGATIVE_SIMILARITY == 0.44


def test_engine_switch_uses_only_configured_local_options(
    queen: app.DameCurieBot,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An explicit local profile replaces Fish. Leave the unset pitch out of the command."""
    _edit(queen, **SPEECH)
    assert apply_provider_reload(queen)
    _edit(
        queen,
        ENABLE_TTS="true",
        ENABLE_TTS_VC="true",
        TTS_ENGINE="local",
        TTS_LOCAL_VOICE="test-voice",
        TTS_LOCAL_SPEED="160",
    )
    assert apply_provider_reload(queen)
    wav = tmp_path / "test.wav"
    wav.touch()
    Path(str(wav) + ".local.wav").touch()
    spawn = AsyncMock(
        return_value=SimpleNamespace(
            communicate=AsyncMock(return_value=(b"", b"")), returncode=0
        )
    )
    monkeypatch.setattr(app.shutil, "which", Mock(return_value="espeak-test"))
    monkeypatch.setattr(app.asyncio, "create_subprocess_exec", spawn)
    assert asyncio.run(app._synthesize_tts_wav("hello", str(wav), queen.config)) == str(
        wav
    )
    speak, convert = spawn.await_args_list
    assert speak.args == (
        "espeak-test",
        "-v",
        "test-voice",
        "-s",
        "160",
        "-w",
        str(wav) + ".local.wav",
        "--",
        "hello",
    )
    assert convert.args[0] == "ffmpeg"


@pytest.mark.parametrize("disable", ["ENABLE_IMAGE_INPUT", "ENABLE_VIDEO_INPUT"])
def test_cache_honors_visual_switch_on_next_http_request(
    queen: app.DameCurieBot, disable: str
) -> None:
    """A DM follow-up with a new endpoint must not replay disabled media."""
    queen._media_context = {}
    queen._control["process_images"] = True
    pixels = "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mNk+A8AAQUBAScY42YAAAAASUVORK5CYII="
    image = {
        "message_id": "80",
        "filename": "still.png",
        "b64": pixels,
        "mime_type": "image/png",
        "is_image": True,
        "source": "attachment",
    }
    queen._cache_media_context("42", [image, image | {"filename": "clip.png"}])
    frame = image | {"filename": "clip.png", "source": "video_frame"}
    queen._cache_media_context(
        "42", [frame, frame | {"filename": "tool.png", "source": "see_video_frame"}]
    )
    assert len(queen._get_media_context("42")) == 3
    _edit(
        queen,
        OPENAI_BASE_URL="https://replacement.example.test/v1",
        **{disable: "false"},
    )
    assert apply_provider_reload(queen)
    media = queen._get_media_context("42")
    assert media == queen._get_media_context("42", message_id=80)
    expected = ["still.png"] if disable == "ENABLE_VIDEO_INPUT" else []
    assert [item["filename"] for item in media] == expected
    provider = _attach_transport(queen.ai_provider)
    asyncio.run(
        provider.generate_chat_completion(
            [{"role": "user", "content": "follow-up"}], media=media
        )
    )
    assert provider._session.urls == [
        "https://replacement.example.test/v1/chat/completions"
    ]
    (payload,) = provider._session.payloads
    assert json.dumps(payload).count("data:image/") == len(expected)
    queen._control["process_images"] = False
    assert not queen._get_media_context("42")


@pytest.fixture
def delayed_video_edit(
    queen: app.DameCurieBot, tone_clip: Path
) -> tuple[SimpleNamespace, asyncio.Event, asyncio.Event]:
    """Pause an edit during video processing, after the bot accepts the original download."""
    queen._control["store_memory"] = False
    queen._media_context = {}
    queen._is_admin = Mock(return_value=False)
    queen._update_recent_users = Mock()
    queen._connection = SimpleNamespace(user=SimpleNamespace(id=1))
    parent = discord_message(77, "https://media.tenor.com/synthetic/clip.mp4")
    queen._fetch_public_payload = AsyncMock(
        return_value=(parent.content, "video/mp4", tone_clip.read_bytes())
    )
    normalize = queen._normalize_gif
    started = asyncio.Event()
    release = asyncio.Event()

    async def delayed_sheet(
        blob: bytes, filename: str, max_size: int
    ) -> tuple[bytes, str, str] | None:
        """Resume the real conversion once the operator requests the new profile."""
        started.set()
        await release.wait()
        return await normalize(blob, filename, max_size)

    queen._normalize_gif = delayed_sheet
    return parent, started, release


@pytest.mark.parametrize("switch", ["ENABLE_IMAGE_INPUT", "ENABLE_VIDEO_INPUT"])
def test_edit_extraction_holds_the_current_provider(
    queen: app.DameCurieBot,
    delayed_video_edit: tuple[SimpleNamespace, asyncio.Event, asyncio.Event],
    switch: str,
) -> None:
    """Only the old endpoint may receive the frame from the overlapping edit."""
    parent, started, release = delayed_video_edit
    reply = discord_message(78, "what changed?")
    reply.reference = SimpleNamespace(message_id=parent.id, resolved=parent)
    messages = [{"role": "user", "content": reply.content}]
    queen._build_messages = AsyncMock(return_value=messages)
    replacement = "https://replacement.example.test/v1"

    async def overlap() -> None:
        """Register a reply to the edited post after the operator requests the new endpoint."""
        task = asyncio.create_task(queen._refresh_edited_message(parent))
        await asyncio.wait_for(started.wait(), timeout=2)
        _edit(queen, OPENAI_BASE_URL=replacement, **{switch: "false"})
        apply_provider_reload(queen)
        state = queen._begin_inflight_context(reply, reply.content)
        state["message_ids"].add(str(parent.id))
        release.set()
        assert await task
        *_, active, _, rebuilt = await queen._apply_inflight_refresh(
            state, reply, reply.content, [], [], "", messages
        )
        current = _attach_transport(queen.ai_provider)
        await current.generate_chat_completion(rebuilt, media=active)
        assert "data:image/jpeg" in json.dumps(current._session.payloads[0])
        assert current._session.urls == [
            "https://primary.example.test/v1/chat/completions"
        ]
        queen._end_inflight_context(state)
        assert apply_provider_reload(queen)
        following = _attach_transport(queen.ai_provider)
        await following.generate_chat_completion(
            messages, media=queen._get_media_context("22", message_id=parent.id)
        )
        assert following._session.urls == [replacement + "/chat/completions"]
        assert following._session.payloads[0]["messages"] == messages

    asyncio.run(overlap())


def test_cancelled_edit_releases_reload(
    queen: app.DameCurieBot,
    delayed_video_edit: tuple[SimpleNamespace, asyncio.Event, asyncio.Event],
) -> None:
    """Cancelling the last edit must let a pending profile take effect."""
    parent, started, _ = delayed_video_edit

    async def cancel() -> None:
        """Check the idle gate before and after cancelling the edit."""
        task = asyncio.create_task(queen._refresh_edited_message(parent))
        await asyncio.wait_for(started.wait(), timeout=2)
        _edit(queen, OPENAI_MODEL="next")
        assert not apply_provider_reload(queen)
        assert queen._provider_reload.status == "pending idle"
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert apply_provider_reload(queen)
        assert queen.ai_provider.model == "next"

    asyncio.run(cancel())


@pytest.mark.parametrize("linked", [True, False])
def test_video_contact_sheet_keeps_its_origin_after_reload(
    queen: app.DameCurieBot, tone_clip: Path, linked: bool
) -> None:
    """Convert an MP4 to a real JPEG. A later model must not receive it with video off."""
    queen._media_context = {}
    url = "https://media.tenor.com/synthetic/clip.mp4"
    queen._fetch_public_payload = AsyncMock(
        return_value=(url, "video/mp4", tone_clip.read_bytes())
    )
    message = SimpleNamespace(
        id=78,
        content=url,
        embeds=[SimpleNamespace(video=SimpleNamespace(url=url))],
    )
    extract = queen._extract_linked_media if linked else queen._extract_embeds
    media = asyncio.run(extract(message))
    (sheet,) = [item for item in media if item.get("is_image")]
    assert sheet["mime_type"] == "image/jpeg"
    assert base64.b64decode(sheet["b64"]).startswith(b"\xff\xd8")
    queen._cache_media_context("42", media)
    assert queen._get_media_context("42")[0]["b64"] == sheet["b64"]
    _edit(queen, ENABLE_VIDEO_INPUT="false", OPENAI_MODEL="next")
    assert apply_provider_reload(queen)
    provider = _attach_transport(queen.ai_provider)
    messages = [{"role": "user", "content": "follow-up"}]
    asyncio.run(
        provider.generate_chat_completion(
            messages, media=queen._get_media_context("42")
        )
    )
    (request,) = provider._session.payloads
    assert request["model"] == "next" and request["messages"] == messages
    assert not queen._get_media_context("42", message_id=78)
    # A new link with an image extension can also resolve to the original video.
    queen._normalize_gif = AsyncMock()
    result = asyncio.run(
        queen.tools["see_image"].execute(
            message, url="https://media.tenor.com/synthetic/preview.png"
        )
    )
    queen._normalize_gif.assert_not_awaited()
    assert "video/mp4" in result and "Video input was off" in result


def test_embed_icons_and_unexpected_images_follow_the_image_switch(
    queen: app.DameCurieBot,
) -> None:
    """Do not download icons or admit an image returned in place of video or audio."""
    _edit(
        queen,
        ENABLE_IMAGE_INPUT="false",
        ENABLE_VIDEO_INPUT="true",
        ENABLE_AUDIO_INPUT="true",
    )
    assert apply_provider_reload(queen)
    icon = SimpleNamespace(icon_url="https://cdn.example.test/icon.png", name="Lee")
    footer = SimpleNamespace(
        icon_url="https://cdn.example.test/badge.png", text="Details"
    )
    video = SimpleNamespace(url="https://cdn.example.test/movie.mp4")
    sound = "https://cdn.example.test/voice.wav"
    queen._fetch_public_payload = AsyncMock(return_value=(video.url, "image/png", PNG))
    message = SimpleNamespace(
        id=82,
        content=sound,
        embeds=[
            SimpleNamespace(
                author=icon, footer=footer, video=video, description="Keep the caption"
            )
        ],
    )
    media = asyncio.run(queen._extract_embeds(message))
    assert [call.args[0] for call in queen._fetch_public_payload.await_args_list] == [
        video.url
    ]
    assert "Keep the caption" in media[0]["text"] and "Details" in media[0]["text"]
    media.extend(asyncio.run(queen._extract_linked_media(message)))
    assert queen._fetch_public_payload.await_args.args[0] == sound
    assert not any(item.get("b64") for item in media)


def test_image_tools_use_active_switch(queen: app.DameCurieBot) -> None:
    """The visual tools must not bypass the switch when a recording is still allowed."""
    queen._control.update(process_images=True, process_audio=True)
    _edit(queen, ENABLE_IMAGE_INPUT="false", ENABLE_VIDEO_INPUT="true")
    assert apply_provider_reload(queen)
    image = queen.tools["see_image"]
    message = SimpleNamespace(id=1, channel=SimpleNamespace(id=2))
    link = "https://cdn.example.test/image.png"
    queen._download_embed_media = AsyncMock(return_value=None)
    assert "disabled" in asyncio.run(image.execute(message, url=link))
    assert "disabled" in asyncio.run(
        image.result_from_blob(PNG, "image/png", link, message)
    )
    queen._download_embed_media.assert_not_awaited()
    queen._extract_video_derivatives = AsyncMock(
        return_value=[{"mime_type": "audio/wav", "b64": "QUJD"}]
    )
    result = asyncio.run(
        queen.tools["see_video"].result_from_blob(b"clip", "video/mp4", link, message)
    )
    assert "__AUDIO_B64__" in result and "__IMAGE_B64__" not in result
    assert queen._extract_video_derivatives.await_args.kwargs["include_frames"] is False


def test_dimension_mismatch_does_not_report_values(
    queen: app.DameCurieBot, caplog: pytest.LogCaptureFixture
) -> None:
    """Name the inconsistent dimensions without including either operator value."""
    _edit(
        queen,
        **(
            EMBED
            | {
                "DAME_CURIE_EMBED_DIM": "7919",
                "DAME_CURIE_EMBED_REQUEST_DIMENSIONS": "7907",
            }
        ),
    )
    assert not apply_provider_reload(queen)
    error = queen._provider_reload.describe()
    assert (
        "DAME_CURIE_EMBED_REQUEST_DIMENSIONS" in error
        and "DAME_CURIE_EMBED_DIM" in error
    )
    assert "7919" not in error + caplog.text and "7907" not in error + caplog.text


def test_forward_reference_uses_only_the_current_file_at_http(
    queen: app.DameCurieBot,
) -> None:
    """Rotate a referenced key and remove it without falling back to the last file."""
    for expected in ("first-test-key", "second-test-key", ""):
        source = {"OPENAI_API_KEY": "${OPENAI_COMPAT_API_KEY}"}
        if expected:
            source["OPENAI_COMPAT_API_KEY"] = expected
        _edit(queen, **source)
        assert apply_provider_reload(queen)
        provider = _attach_transport(queen.ai_provider)
        session = provider._session
        session.post = Mock(wraps=session.post)
        asyncio.run(
            provider.generate_chat_completion([{"role": "user", "content": "hello"}])
        )
        headers = session.post.call_args.kwargs["headers"]
        if expected:
            assert headers["Authorization"] == f"Bearer {expected}"
        else:
            assert "Authorization" not in headers
