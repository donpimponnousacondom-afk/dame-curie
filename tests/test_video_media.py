"""Direct video-link handling and provider-safe audio/frame extraction."""

import asyncio
import base64
import json
import subprocess
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from bot import DameCurieBot, ToolCircuitBreaker
from bot_tools import FetchUrlTool, SeeImageTool, SeeVideoTool, YouTubeTool
from test_cache_prefix import ROUTE, cache_bot as cache_bot
from test_foreground_observability import Message, foreground_bot as foreground_bot, tool_call
from test_providers import FakeResponse, FakeSequenceSession
from tool_schemas import RESULT_TOOL_NAMES, TOOL_PARAMETERS


def _message():
    return SimpleNamespace(id=7, channel=SimpleNamespace(id=8), guild=None)


def test_video_tool_is_registered_and_keeps_youtube_on_its_own_path():
    assert "see_video" in TOOL_PARAMETERS
    assert "see_video" in RESULT_TOOL_NAMES
    assert SeeVideoTool.looks_video("https://cdn.example/clip.mp4")
    assert not SeeVideoTool.looks_video(
        "https://www.youtube.com/watch.mp4?v=dQw4w9WgXcQ"
    )
    assert SeeVideoTool.looks_video("https://notyoutube.com/clip.mp4")
    assert not SeeVideoTool.looks_video("https://example.com/article")


@pytest.mark.parametrize("images", [True, False])
def test_youtube_caption_and_thumbnail_at_http(cache_bot: SimpleNamespace, images: bool) -> None:
    """The first request includes the transcript and at most one copy of the thumbnail."""
    bot = cache_bot
    bot.config.ENABLE_IMAGE_INPUT = images
    bot._control["process_images"] = True
    bot.tools["youtube"] = tool = YouTubeTool(bot)
    tool._video_info = AsyncMock(return_value={"title": "Synthetic"})
    tool._download_transcript = AsyncMock(return_value="A fox on the pier.")
    tool._extract_frames = AsyncMock(return_value=[])
    pixels = "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mNk+A8AAQUBAScY42YAAAAASUVORK5CYII="
    tool._thumbnail_image = AsyncMock(return_value=f"thumbnail\n__IMAGE_B64__{pixels}__END_IMAGE_B64__")
    bot.ai_provider._session = session = FakeSequenceSession([FakeResponse()])
    message = Message()
    message.mentions = []
    message.content = "https://youtu.be/dQw4w9WgXcQ"
    asyncio.run(DameCurieBot._handle_message(bot, message))
    (request,) = session.payloads
    prompt = json.dumps(request["messages"])
    assert "A fox on the pier." in prompt
    assert "__IMAGE_B64__" not in prompt
    assert prompt.count("data:image/") == int(images)
    assert tool._thumbnail_image.await_count == int(images)
    if not images:
        tool._extract_frames.assert_not_awaited()
        assert pixels not in prompt


def test_youtube_keeps_captions_when_video_frames_are_disabled() -> None:
    """An explicit timestamp cannot bypass disabled video input."""
    tool = YouTubeTool(SimpleNamespace(config=SimpleNamespace(ENABLE_VIDEO_INPUT=False)))
    tool._video_info = AsyncMock(return_value={"title": "Synthetic"})
    tool._download_transcript = AsyncMock(return_value="A fox on the pier.")
    tool._extract_frames = AsyncMock(return_value=["frame"])
    tool._thumbnail_image = AsyncMock(return_value="")
    result = asyncio.run(tool.execute(None, url="https://youtu.be/dQw4w9WgXcQ", timestamps="0:02"))
    assert "A fox on the pier." in result and "video input is disabled" in result
    tool._extract_frames.assert_not_awaited()


def test_fetch_url_delegates_direct_video_without_decoding_it(monkeypatch):
    calls = []

    async def delegate(self, message, *, url=None, **kwargs):
        calls.append(url)
        return "video handled"

    monkeypatch.setattr("bot_tools.SeeVideoTool.execute", delegate)
    bot = SimpleNamespace(
        _control={"process_images": True, "process_audio": True},
        _download_embed_media=lambda *args, **kwargs: None,
    )
    result = asyncio.run(
        FetchUrlTool(bot).execute(_message(), url="https://cdn.example/clip.mp4")
    )

    assert result == "video handled"
    assert calls == ["https://cdn.example/clip.mp4"]


@pytest.mark.parametrize(
    ("name", "mime"),
    [("clip.mp3", "audio/mpeg"), ("voice.opus", "application/octet-stream"), ("note.OGA", ""), ("audio.wma", "")],
)
def test_fetch_url_rejects_audio_payload_as_text(monkeypatch: pytest.MonkeyPatch, name: str, mime: str) -> None:
    """The actual audio type and known recording extensions both exclude text decoding."""
    url = f"https://cdn.example/{name}"
    fetch = AsyncMock(return_value=(url, mime, b"\xff\xfe\x00\x01"))
    monkeypatch.setattr("bot_tools._fetch_public_url", fetch)
    bot = SimpleNamespace(
        _control={"process_audio": True, "audio_input_disabled_models": ["vision"]},
        ai_provider=SimpleNamespace(model="vision"),
    )
    result = asyncio.run(FetchUrlTool(bot).execute(_message(), url=url))

    assert result.startswith("Error:")
    assert "audio media" in result
    assert "Direct audio input is off" in result
    assert "can hear it" not in result
    assert "\ufffd" not in result


def test_video_tool_returns_frames_and_audio_for_followup_input():
    derived = [
        {
            "b64": base64.b64encode(b"jpeg").decode(),
            "mime_type": "image/jpeg",
            "filename": "frame.jpg",
            "is_image": True,
        },
        {
            "b64": base64.b64encode(b"wav").decode(),
            "mime_type": "audio/wav",
            "filename": "audio.wav",
            "is_image": False,
        },
    ]
    cached = []

    async def extract(*args, **kwargs):
        return derived

    bot = SimpleNamespace(
        _control={"process_images": True, "process_audio": True},
        config=SimpleNamespace(ENABLE_VIDEO_INPUT=True),
        _max_media_bytes=lambda: 1024,
        _extract_video_derivatives=extract,
        _cache_media_context=lambda channel_id, media: cached.append(
            (channel_id, media)
        ),
    )
    result = asyncio.run(
        SeeVideoTool(bot).result_from_blob(
            b"video", "video/mp4", "https://cdn.example/clip.mp4", _message()
        )
    )

    assert "__IMAGE_B64__" in result
    assert "__AUDIO_B64__" in result
    assert "audio track was extracted" in result
    assert cached and cached[0][0] == "8"
    assert len(cached[0][1]) == 1


@pytest.fixture
def tone_clip(tmp_path: Path) -> Path:
    """Produce a real video with sound to distinguish its bytes from extracted frames."""
    clip = tmp_path / "tone.mp4"
    subprocess.run(
        [
            "ffmpeg", "-nostdin", "-v", "error",
            "-f", "lavfi", "-i", "color=blue:size=64x64:rate=8:duration=1",
            "-f", "lavfi", "-i", "sine=frequency=440:duration=1",
            "-threads", "1", "-c:v", "libx264", "-c:a", "aac", str(clip),
        ],
        check=True, timeout=15,
    )
    return clip


@pytest.mark.parametrize("enabled", [False, True])
def test_video_keeps_frames_and_only_processes_sound_for_the_selected_model(
    tone_clip: Path, monkeypatch: pytest.MonkeyPatch, enabled: bool,
) -> None:
    """Check both normalization and tool delivery with a real clip and a synthetic tone."""
    clip = tone_clip
    bot = SimpleNamespace(
        _control={"process_audio": True, "audio_input_disabled_models": ["vision"]},
        ai_provider=SimpleNamespace(model="with-audio" if enabled else "vision"),
        config=SimpleNamespace(ENABLE_VIDEO_INPUT=True),
        _ffmpeg_input_argv=DameCurieBot._ffmpeg_input_argv,
        _media_item=DameCurieBot._media_item,
    )
    bot._extract_video_derivatives = DameCurieBot._extract_video_derivatives.__get__(bot)
    process = AsyncMock(wraps=asyncio.create_subprocess_exec)
    monkeypatch.setattr(asyncio, "create_subprocess_exec", process)
    original = clip.read_bytes()
    normalized = asyncio.run(DameCurieBot._normalize_video(bot, original, clip.name, 1_000_000))
    assert normalized is not None
    clip.write_bytes(normalized[0])
    streams = subprocess.check_output(
        ["ffprobe", "-v", "error", "-show_entries", "stream=codec_type", "-of", "csv=p=0", str(clip)],
        text=True, timeout=15,
    ).splitlines()
    assert "video" in streams
    assert ("audio" in streams) is enabled
    # The tool starts from the original video bytes, including the soundtrack.
    result = asyncio.run(SeeVideoTool(bot).result_from_blob(
        original, "video/mp4", "https://cdn.example/clip.mp4", _message(),
    ))
    assert any("-vn" in call.args for call in process.await_args_list) is enabled
    assert "__IMAGE_B64__" in result
    assert ("__AUDIO_B64__" in result) is enabled
    assert ("Direct audio input is off" in result) is not enabled


def test_frames_without_a_track_do_not_imply_silence() -> None:
    """An audio-capable model still needs evidence for the soundtrack."""
    bot = SimpleNamespace(
        _control={"process_audio": True},
        _extract_video_derivatives=AsyncMock(return_value=[
            {"is_image": True, "mime_type": "image/jpeg", "b64": "QUJD"},
        ]),
    )
    result = asyncio.run(SeeVideoTool(bot).result_from_blob(
        b"video", "video/mp4", "https://cdn.example/clip.mp4", _message(),
    ))
    assert "No audio was extracted" in result
    assert "__IMAGE_B64__" in result and "__AUDIO_B64__" not in result


@pytest.fixture
def visual_tool_bot(cache_bot: SimpleNamespace) -> SimpleNamespace:
    """Replace the canned tool results with real media downloads and native dispatch."""
    bot = cache_bot
    bot.config.ENABLE_IMAGE_INPUT = True
    bot.tools["see_image"] = SeeImageTool(bot)
    bot.tools["fetch_url"] = FetchUrlTool(bot)
    bot._tool_breaker = ToolCircuitBreaker()
    bot._record_llm_trace = AsyncMock()
    bot._media_item = DameCurieBot._media_item
    bot._is_gif_page_url = DameCurieBot._is_gif_page_url
    bot._normalize_gif = AsyncMock(return_value=None)
    bot._ffmpeg_input_argv = DameCurieBot._ffmpeg_input_argv
    for name in ("_dispatch_tool_calls", "_download_embed_media", "_extract_video_derivatives"):
        setattr(bot, name, getattr(DameCurieBot, name).__get__(bot))
    return bot


@pytest.mark.parametrize(
    ("tool", "mime", "audio"),
    [
        ("see_image", "audio/mpeg", "switch"),
        ("fetch_url", "audio/mpeg", "on"),
        ("see_image", "video/mp4", "off"),
        ("fetch_url", "video/mp4", "switch"),
        ("see_image", "video/mp4", "on"),
    ],
)
def test_image_url_cannot_send_a_recording_or_video_as_pixels(
    visual_tool_bot: SimpleNamespace, tone_clip: Path, tool: str, mime: str, audio: str,
) -> None:
    """Check the real tool follow-up when an image URL returns a different media type."""
    bot = visual_tool_bot
    bot._control.update(
        process_images=True, process_audio=True, store_memory=False,
        audio_input_disabled_models=["model"] if audio == "off" else [],
    )
    DameCurieBot._sync_audio_input_flags(bot)
    suffix = "gif" if tool == "fetch_url" else "png"
    url = f"https://cdn.example/preview.{suffix}"
    raw = tone_clip.read_bytes() if mime == "video/mp4" else b"ID3synthetic recording"
    bot._fetch_public_payload = AsyncMock(return_value=(url, mime, raw))

    async def acquire(**kwargs: object) -> None:
        """Apply the operator change after the tool runs and before the next request."""
        if audio == "switch" and bot._fetch_public_payload.await_count:
            bot._control["audio_input_disabled_models"] = ["model"]
            DameCurieBot._sync_audio_input_flags(bot)

    bot._acquire_ai_slot = AsyncMock(side_effect=acquire)
    call = tool_call(tool, url=url, explanation="Inspect this preview.")
    assistant = {"role": "assistant", "content": "", "tool_calls": [call]}
    response = FakeResponse()
    response.json = AsyncMock(return_value={"choices": [{"message": assistant}]})
    session = FakeSequenceSession([response, FakeResponse()])
    bot.ai_provider._session = session
    message = Message()
    message.mentions = []
    asyncio.run(DameCurieBot._handle_message(bot, message))

    bot._fetch_public_payload.assert_awaited_once()
    bot._normalize_gif.assert_not_awaited()
    initial, followup = session.payloads
    assert set(initial) == set(followup) == {"model", "tools", "messages", "provider"}
    assert initial["provider"] == followup["provider"] == ROUTE
    prompt = json.dumps(followup["messages"])
    assert base64.b64encode(raw).decode() not in prompt
    assert "video_url" not in prompt
    includes_audio = mime == "video/mp4" and audio == "on"
    assert ("input_audio" in prompt) is includes_audio
    expected = "yes" if includes_audio else "no"
    assert f"Audio included in this request: {expected}" in prompt
    assert ("Direct audio input is off for this model" in prompt) is (audio != "on")
    if mime == "audio/mpeg":
        assert "Error: URL returned audio/mpeg" in prompt
        assert "image_url" not in prompt
    else:
        parts = followup["messages"][-1]["content"]
        frames = [part["image_url"]["url"] for part in parts if part["type"] == "image_url"]
        assert frames and all(base64.b64decode(frame.split(",")[1]).startswith(b"\xff\xd8\xff") for frame in frames)


@pytest.mark.parametrize("switch", ["tool", "video"])
def test_image_link_respects_disabled_video_processing(switch: str) -> None:
    """A video from a visual URL has the same controls as a direct video link."""
    bot = SimpleNamespace(
        _control={"disabled_tools": ["see_video"] if switch == "tool" else []},
        config=SimpleNamespace(ENABLE_VIDEO_INPUT=switch != "video"),
        _download_embed_media=AsyncMock(return_value={"b64": "QUJD", "mime_type": "video/mp4"}),
        _extract_video_derivatives=AsyncMock(),
    )
    result = asyncio.run(SeeImageTool(bot).execute(_message(), url="https://cdn.example/preview.png"))
    bot._extract_video_derivatives.assert_not_awaited()
    assert result.startswith("Error:") and "disabled" in result
    assert "__IMAGE_B64__" not in result
