"""Direct video-link handling and provider-safe audio/frame extraction."""

import asyncio
import base64
import subprocess
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from bot import DameCurieBot
from bot_tools import FetchUrlTool, SeeVideoTool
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


@pytest.mark.parametrize("enabled", [False, True])
def test_video_keeps_frames_and_only_processes_sound_for_the_selected_model(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, enabled: bool,
) -> None:
    """Check both normalization and tool delivery with a real clip and a synthetic tone."""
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
