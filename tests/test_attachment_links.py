"""A file that is not media reaches her as a link, never as pasted contents.

Root, 1 December 2026: a long paste that Discord turns into `message.txt` and a
dragged file take the same path. Her prompt never holds a file's contents.
"""

import asyncio
import base64
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from bot import DameCurieBot
from providers import OpenAICompatibleProvider
from test_providers import FakeSession

PASTE_SIZE = 64_628


class _File:
    """A Discord attachment that fails the test when the bot downloads it."""

    def __init__(self, filename, content_type, size):
        self.filename = filename
        self.content_type = content_type
        self.size = size
        self.url = f"https://cdn.discordapp.com/attachments/1/2/{filename}?ex=6b107b69"

    async def read(self):
        pytest.fail(f"{self.filename} was downloaded into her prompt")


def _bot(process_images=True, process_audio=False):
    async def _no_stickers(_message, _max_size):
        return []

    bot = SimpleNamespace(
        _control={"process_images": process_images, "process_audio": process_audio},
        config=SimpleNamespace(
            ENABLE_VIDEO_INPUT=True, ENABLE_AUDIO_INPUT=process_audio
        ),
        _payload_attr_list=DameCurieBot._payload_attr_list,
        _media_item=DameCurieBot._media_item,
        _extract_sticker_emoji_media=_no_stickers,
        _recent_users={},
    )
    bot._max_media_bytes = DameCurieBot._max_media_bytes.__get__(bot)
    return bot


def _message(*attachments):
    return SimpleNamespace(
        id=55,
        content="host this",
        attachments=list(attachments),
        embeds=[],
        stickers=[],
    )


def _extract(bot, *attachments):
    return asyncio.run(DameCurieBot._extract_media(bot, _message(*attachments)))


@pytest.mark.parametrize(
    ("filename", "content_type", "size", "mime"),
    [
        ("message.txt", "text/plain; charset=utf-8", PASTE_SIZE, "text/plain"),
        ("index.html", "text/html; charset=utf-8", PASTE_SIZE, "text/html"),
        ("notes.txt", "text/plain", 300, "text/plain"),
        ("server.log", "text/plain", 2 * 1024 * 1024, "text/plain"),
        ("game.zip", "application/zip", 4096, "application/zip"),
        ("bundle.zip", "image/png", 4096, "image/png"),
        ("report.pdf", "application/pdf", 90_000, "application/pdf"),
        ("blob", None, 10, "type not given"),
    ],
)
def test_every_file_that_is_not_media_is_a_link(filename, content_type, size, mime):
    attachment = _File(filename, content_type, size)
    images, media = _extract(_bot(), attachment)
    assert images == []
    assert media == [
        {
            "b64": "",
            "mime_type": mime,
            "filename": filename,
            "is_image": False,
            "is_text": False,
            "text": "",
            "message_id": 55,
            "is_file": True,
            "size": size,
            "url": attachment.url,
        }
    ]


def test_a_long_paste_and_a_dragged_file_give_her_the_same_line():
    paste = _File("message.txt", "text/plain; charset=utf-8", PASTE_SIZE)
    dragged = _File("index.html", "text/html; charset=utf-8", PASTE_SIZE)
    _images, media = _extract(_bot(), paste, dragged)
    summary = DameCurieBot._format_media_summary(media, [])
    assert summary == (
        "Attached files. Their contents are not in your prompt. "
        "Download a file to read or use it. "
        "Discord links expire after about 24 hours:\n"
        f"1. message.txt (text/plain, {PASTE_SIZE} bytes): {paste.url}\n"
        f"2. index.html (text/html, {PASTE_SIZE} bytes): {dragged.url}"
    )


def test_file_links_reach_her_without_image_and_audio_input():
    attachment = _File("message.txt", "text/plain", PASTE_SIZE)
    images, media = _extract(_bot(process_images=False), attachment)
    assert images == []
    assert [(item["filename"], item["is_file"]) for item in media] == [
        ("message.txt", True)
    ]


def test_an_image_next_to_a_file_is_still_read_as_media():
    png = b"\x89PNG\r\n\x1a\n" + b"\x00" * 8

    class _Image(_File):
        async def read(self):
            return png

    bot = _bot()

    async def _read(attachment, *, max_bytes):
        return await attachment.read()

    bot._read_attachment_bytes = _read
    image = _Image("cat.png", "image/png", len(png))
    paste = _File("message.txt", "text/plain", PASTE_SIZE)
    images, media = _extract(bot, image, paste)
    assert len(images) == 1
    assert [
        (item["filename"], item["is_image"], bool(item["b64"])) for item in media
    ] == [
        ("cat.png", True, True),
        ("message.txt", False, False),
    ]


def test_embed_text_still_reaches_her_in_full():
    embed = DameCurieBot._media_item(
        b64="",
        mime_type="text/plain",
        filename="discord-embeds.txt",
        is_image=False,
        is_text=True,
        text="Embed title\nEmbed body",
        message_id=55,
        source="embed",
    )
    summary = DameCurieBot._format_media_summary([embed], [])
    assert summary == (
        "Embed text: discord-embeds.txt (text/plain). Full contents follow:\n"
        "```text\nEmbed title\nEmbed body\n```"
    )


def test_the_paste_of_1_december_fits_the_live_prompt_budget():
    """At 21:11 the pasted copy plus her tool contract exceeded 72,000 characters."""
    html = (b"<!DOCTYPE html>\n" + b"<p>zombie</p>\n" * PASTE_SIZE)[:PASTE_SIZE]

    class _Paste(_File):
        async def read(self):
            return html

    bot = _bot()

    async def _read(attachment, *, max_bytes):
        return await attachment.read()

    bot._read_attachment_bytes = _read
    paste = _Paste("message.txt", "text/plain; charset=utf-8", PASTE_SIZE)
    _images, media = _extract(bot, paste)
    live_input = "host this 1:1\n" + DameCurieBot._format_media_summary(media, [])
    messages = [
        {"role": "system", "content": "## Tool contract\n" + "t" * 25_000},
        {"role": "user", "content": live_input},
    ]
    budget_bot = SimpleNamespace(_control={"prompt_context_tokens": 96_000})
    assert DameCurieBot._apply_prompt_budget(budget_bot, messages) == messages
    assert "zombie" not in live_input


def test_a_failed_media_download_is_in_her_prompt_with_its_cause():
    """Root, 1 December 2026: she sees which media failed and why."""

    class _Missing(_File):
        async def read(self):
            raise RuntimeError("404 Not Found")

    bot = _bot()

    async def _read(attachment, *, max_bytes):
        return await attachment.read()

    bot._read_attachment_bytes = _read
    image = _Missing("cat.png", "image/png", 2048)
    paste = _File("message.txt", "text/plain", PASTE_SIZE)
    images, media = _extract(bot, image, paste)
    assert images == []
    summary = DameCurieBot._format_media_summary(media, [])
    assert summary == (
        "Attached files. Their contents are not in your prompt. "
        "Download a file to read or use it. "
        "Discord links expire after about 24 hours:\n"
        f"1. message.txt (text/plain, {PASTE_SIZE} bytes): {paste.url}\n"
        "Media attachments unavailable for this turn:\n"
        f"1. cat.png (image/png): {image.url} (RuntimeError: 404 Not Found)"
    )


def test_media_over_the_size_limit_is_in_her_prompt_with_the_limit():
    """Root, 1 December 2026: a skipped image is not dropped without a word."""
    size = 11 * 1024 * 1024
    image = _File("huge.png", "image/png", size)
    images, media = _extract(_bot(), image)
    assert images == []
    assert DameCurieBot._format_media_summary(media, []) == (
        "Media attachments unavailable for this turn:\n"
        f"1. huge.png (image/png): {image.url} "
        f"({size} bytes, over the {10 * 1024 * 1024}-byte media limit)"
    )


@pytest.mark.parametrize(
    ("media_count", "media_bytes", "cause"),
    [
        (12, 0, "this turn already holds 12 media items, the limit is 12"),
        (3, 20 * 1024 * 1024, "this turn already used its 20 MiB media budget"),
        (
            3,
            20 * 1024 * 1024 - 1000,
            "2048 bytes, over the 1000 bytes left in the media budget of this turn",
        ),
    ],
)
def test_the_turn_media_budget_names_the_limit_that_skipped_the_image(
    media_count, media_bytes, cause, monkeypatch
):
    """Sol, PR #59 round 4: each turn budget limit gives its own exact cause."""
    turn = SimpleNamespace(media_count=media_count, media_bytes=media_bytes)
    monkeypatch.setattr("bot.current_foreground_turn", lambda: turn)
    image = _File("cat.png", "image/png", 2048)
    images, media = _extract(_bot(), image)
    assert images == []
    assert [(item["filename"], item["error"]) for item in media] == [("cat.png", cause)]


def test_file_links_do_not_read_the_media_size_setting_without_media_input():
    """Sol, PR #59 round 5: an invalid size setting only matters for media."""
    bot = _bot(process_images=False)
    bot._control["max_image_size_mb"] = "10 MiB"
    attachment = _File("message.txt", "text/plain", PASTE_SIZE)
    images, media = _extract(bot, attachment)
    assert images == []
    assert [(item["filename"], item["is_file"]) for item in media] == [
        ("message.txt", True)
    ]


@pytest.mark.parametrize(
    ("filename", "content_type"),
    [
        ("voice-message.ogg", "audio/ogg; codecs=opus"),
        ("song.OGG", None),
        ("clip.opus", "application/octet-stream"),
        ("recording", "audio/webm"),
        ("voice", None),
    ],
)
def test_model_without_audio_gets_the_link_and_reason_only(
    filename: str, content_type: str | None,
) -> None:
    """A voice attachment must not consume a download or a payload slot."""
    bot = _bot(process_audio=True)
    bot.ai_provider = SimpleNamespace(model="vision")
    bot._control["audio_input_disabled_models"] = ["vision"]
    bot._read_attachment_bytes = DameCurieBot._read_attachment_bytes.__get__(bot)
    recording = _File(filename, content_type, 720)
    if filename == "voice":
        recording.duration = 37
        recording.waveform = b"sample"
    images, media = _extract(bot, recording)
    assert images == []
    assert len(media) == 1
    assert not media[0]["b64"]
    assert media[0]["url"] == recording.url
    summary = DameCurieBot._format_media_summary(media, [])
    assert recording.url in summary
    assert "Direct audio input was off" in summary
    assert "Download a file" not in summary


def test_image_switch_keeps_the_link_without_downloading_when_audio_is_on() -> None:
    """Audio input alone must not trigger an image download or remove the attachment link."""
    bot = _bot(process_audio=True)
    bot.config.ENABLE_IMAGE_INPUT = False
    bot._read_attachment_bytes = AsyncMock(return_value=b"unused")
    picture = _File("view.png", "image/png", 100)
    images, media = _extract(bot, picture)
    bot._read_attachment_bytes.assert_not_awaited()
    assert not images and not media[0]["b64"] and "error" not in media[0]
    summary = DameCurieBot._format_media_summary(media, [])
    assert picture.url in summary and "Image input is off" in summary


def test_global_audio_switch_keeps_the_voice_note_notice_without_images() -> None:
    """An attachment-only turn needs a useful description even with both switches off."""
    bot = _bot(process_images=False, process_audio=False)
    images, media = _extract(bot, _File("note.ogg", "audio/ogg", 200))
    assert not images
    assert "Direct audio input was off" in DameCurieBot._format_media_summary(media, [])


def test_mixed_attachments_keep_the_image_when_audio_is_off() -> None:
    """Only the screenshot should take space in the request."""
    bot = _bot(process_audio=True)
    bot.ai_provider = SimpleNamespace(model="vision")
    bot._control["audio_input_disabled_models"] = ["vision"]
    screenshot = _File("receipt.png", "image/png", 12)
    voice = _File("voice.ogg", "audio/ogg", 1024)
    bot._read_attachment_bytes = AsyncMock(return_value=b"\x89PNG\r\n\x1a\n")
    images, media = _extract(bot, voice, screenshot)
    assert len(images) == 1
    assert bot._read_attachment_bytes.await_count == 1
    assert bot._read_attachment_bytes.await_args.args == (screenshot,)
    summary = DameCurieBot._format_media_summary(media, [item for item in media if item["b64"]])
    assert "Images available" in summary and screenshot.url in summary
    assert "Direct audio input was off" in summary and voice.url in summary
    assert "Audio attached" not in summary


def test_enabled_audio_is_labeled_only_when_admitted() -> None:
    """A downloaded recording can still miss the turn's media allowance."""
    bot = _bot(process_audio=True)
    bot._read_attachment_bytes = AsyncMock(return_value=b"sound")
    images, media = _extract(bot, _File("memo.ogg", "audio/ogg", 5))
    assert not images and media[0]["b64"]
    assert "Recording sources for this turn" in DameCurieBot._format_media_summary(media, media)
    assert "link only" not in DameCurieBot._format_media_summary(media, media)
    assert "link only" in DameCurieBot._format_media_summary(media, [])


def test_disabled_video_explains_why_neither_frames_nor_sound_arrived() -> None:
    """The video switch must apply before the download."""
    bot = _bot(process_audio=True)
    bot.config.ENABLE_VIDEO_INPUT = False
    bot._read_attachment_bytes = DameCurieBot._read_attachment_bytes.__get__(bot)
    video = _File("party.mp4", "video/mp4", 1400)
    images, media = _extract(bot, video)
    assert not images
    assert "Video input is off" in DameCurieBot._format_media_summary(media, [])
    assert not media[0]["b64"] and media[0]["url"] == video.url


@pytest.mark.parametrize(
    ("name", "mime", "blob", "expected_format"),
    [
        ("voice", None, b"OggS\x00example", "ogg"),
        ("voice.png", None, b"OggS\x00example", "ogg"),
        ("clip.opus", "application/octet-stream", b"OggS\x00example", "ogg"),
        ("memo.MP3", "application/octet-stream", b"ID3example", "mp3"),
        ("cover.png", "audio/mpeg", b"ID3example", "mp3"),
        ("cover.gif", "audio/mpeg", b"ID3example", "mp3"),
        ("cover.svg", "audio/mpeg", b"ID3example", "mp3"),
        ("clip.webm", "audio/webm", b"\x1aE\xdf\xa3example", "webm"),
        ("clip.opus", "audio/opus", b"opus", "opus"),
        ("clip.aac", "application/octet-stream", b"\xff\xf1sample", "aac"),
        ("clip.wma", "application/octet-stream", b"example", "wma"),
    ],
)
def test_recording_type_survives_to_the_request(
    name: str, mime: str | None, blob: bytes, expected_format: str,
) -> None:
    """A forwarded recording needs a real audio part before chat can claim it was attached."""
    bot = _bot(process_audio=True)
    recording = _File(name, mime, len(blob))
    bot._normalize_gif = AsyncMock(return_value=None)
    if name in {"voice", "voice.png"}:
        recording.duration = 37
        recording.waveform = b"example"
    bot._read_attachment_bytes = AsyncMock(return_value=blob)
    message = _message()
    message.message_snapshots = [_message(recording)]
    images, media = asyncio.run(DameCurieBot._extract_media(bot, message))
    bot._normalize_gif.assert_not_awaited()
    assert not images and media[0]["source"] == "forward"
    active = DameCurieBot._current_binary_media(bot, media)
    summary = DameCurieBot._format_media_summary(media, active)
    assert "Recording sources for this turn" in summary and recording.url in summary
    provider = OpenAICompatibleProvider("https://provider.invalid/v1", "audio-model", enable_audio_input=True)
    provider.available = True
    provider._session = FakeSession()
    asyncio.run(provider.generate_chat_completion([{"role": "user", "content": summary}], media=active))
    assert provider._session.payloads == [{
        "model": "audio-model",
        "messages": [{"role": "user", "content": [
            {"type": "text", "text": summary},
            {"type": "input_audio", "input_audio": {
                "data": base64.b64encode(blob).decode("ascii"), "format": expected_format,
            }},
        ]}],
    }]


def test_unidentified_recording_keeps_its_url_and_cause() -> None:
    """Voice metadata alone does not establish a container format."""
    bot = _bot(process_audio=True)
    recording = _File("voice", None, 10)
    recording.duration = 37
    recording.waveform = b"example"
    bot._read_attachment_bytes = AsyncMock(return_value=b"unidentified")
    images, media = _extract(bot, recording)
    assert not images and not DameCurieBot._current_binary_media(bot, media)
    summary = DameCurieBot._format_media_summary(media, [])
    assert recording.url in summary and "unknown recording format" in summary
    assert "Audio attached" not in summary


@pytest.mark.parametrize("mime", ["video/webm", "application/octet-stream"])
def test_audio_only_video_keeps_its_link_on_a_frames_only_model(mime: str) -> None:
    """An uploaded WebM recording may have no video frames to show."""
    bot = _bot(process_audio=False)
    bot._read_attachment_bytes = AsyncMock(return_value=b"recording")
    bot._normalize_video = AsyncMock(return_value=None)
    bot._extract_video_derivatives = AsyncMock(return_value=[])
    clip = _File("recording.webm", mime, 9)
    images, media = _extract(bot, clip)
    assert not images and not DameCurieBot._current_binary_media(bot, media)
    summary = DameCurieBot._format_media_summary(media, [])
    assert clip.url in summary and "No video frames" in summary and "Direct audio input was off" in summary


def test_audio_disabled_after_download_still_has_a_link() -> None:
    """The control can change while chat waits for another attachment."""
    bot = _bot(process_audio=True)
    bot._read_attachment_bytes = AsyncMock(return_value=b"sound")
    recording = _File("memo.ogg", "audio/ogg", 5)
    _, media = _extract(bot, recording)
    bot._control["process_audio"] = False
    active = DameCurieBot._current_binary_media(bot, media)
    assert not active
    summary = DameCurieBot._format_media_summary(media, active)
    assert recording.url in summary and "link only" in summary
    assert "Audio attached" not in summary
