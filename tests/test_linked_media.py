"""Media posted as a bare link, not an upload.

Discord unfurls only some links into embeds and never audio ones, so these
references used to reach the model as plain text - it could read the URL but
never see or hear what was behind it.
"""

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from bot import DameCurieBot
from bot_tools import SeeImageTool, SeeVideoTool


refs = DameCurieBot._media_link_refs


def test_ignores_non_media_but_recognizes_video_links():
    assert refs("https://e.com/v.mp4 https://e.com/doc.pdf https://e.com/page") == [
        ("https://e.com/v.mp4", ".mp4")
    ]


def test_youtube_is_not_stolen_by_generic_video_path():
    assert refs("https://www.youtube.com/video.mp4 https://youtu.be/watch.mp4") == []


def test_collapses_duplicate_urls():
    assert refs("https://e.com/a.png and again https://e.com/a.png") == [
        ("https://e.com/a.png", ".png")
    ]


class _FakeMessage:
    def __init__(self, content):
        self.content = content
        self.id = 4242


def _harness(control):
    """A stand-in `self` for _extract_linked_media: no network, no bot."""
    import types

    calls = []

    async def _download(url, filename, max_size, message_id):
        calls.append((url, filename))
        mime = "video/mp4" if url.endswith((".mp4", ".webm", ".mov")) else "image/png"
        return {"b64": "AAA=", "mime_type": mime, "filename": filename, "url": url}

    fake = types.SimpleNamespace(
        _control=control,
        config=types.SimpleNamespace(ENABLE_VIDEO_INPUT=True),
        _max_media_bytes=lambda: 10 * 1024 * 1024,
        _download_embed_media=_download,
        _media_link_refs=DameCurieBot._media_link_refs,
        _LINK_IMAGE_EXTS=DameCurieBot._LINK_IMAGE_EXTS,
        _LINK_AUDIO_EXTS=DameCurieBot._LINK_AUDIO_EXTS,
        _LINK_VIDEO_EXTS=DameCurieBot._LINK_VIDEO_EXTS,
    )
    return fake, calls


def _run(control, content, **kwargs):
    fake, calls = _harness(control)
    media = asyncio.run(
        DameCurieBot._extract_linked_media(fake, _FakeMessage(content), **kwargs)
    )
    return media, [u for u, _ in calls]


def test_nothing_fetched_when_both_off():
    media, fetched = _run(
        {"process_images": False, "process_audio": False},
        "https://e.com/a.png https://e.com/b.wav",
    )
    assert fetched == []
    assert media == []


def test_caps_at_five_items():
    content = " ".join(f"https://e.com/{i}.png" for i in range(9))
    media, fetched = _run({"process_images": True, "process_audio": True}, content)
    assert len(fetched) == 5
    assert len(media) == 5


def test_video_link_can_keep_audio_when_images_are_disabled():
    fake, calls = _harness({"process_images": False, "process_audio": True})
    seen = {}

    async def _derive(item, max_size, *, source_prefix):
        seen["include"] = fake._control["process_images"]
        return [
            {
                "b64": "UkFXX0FVRElP",
                "mime_type": "audio/wav",
                "filename": "clip-audio.wav",
                "is_image": False,
                "message_id": 4242,
            }
        ]

    fake._extract_video_item_derivatives = _derive
    media = asyncio.run(
        DameCurieBot._extract_linked_media(
            fake, _FakeMessage("https://e.com/clip.mp4")
        )
    )

    assert [url for url, _ in calls] == ["https://e.com/clip.mp4"]
    assert seen["include"] is False
    assert media[0]["mime_type"] == "audio/wav"


def test_video_link_is_skipped_when_video_input_is_disabled():
    fake, calls = _harness({"process_images": True, "process_audio": True})
    fake.config.ENABLE_VIDEO_INPUT = False
    media = asyncio.run(
        DameCurieBot._extract_linked_media(
            fake, _FakeMessage("https://e.com/clip.mp4")
        )
    )

    assert calls == []
    assert media == []


def test_model_exception_skips_audio_links_and_keeps_images() -> None:
    """Pasted recordings follow the same capability as uploads."""
    bot, calls = _harness({"process_images": True, "process_audio": True, "audio_input_disabled_models": ["vision"]})
    bot.ai_provider = SimpleNamespace(model="vision")
    message = _FakeMessage("https://e.com/memo.ogg https://e.com/photo.png")
    media = asyncio.run(DameCurieBot._extract_linked_media(bot, message))
    assert [url for url, _ in calls] == ["https://e.com/photo.png"]
    assert [item["mime_type"] for item in media] == ["image/png"]


def test_mislabelled_image_link_cannot_advertise_audio() -> None:
    """An image link can redirect to a recording with an unrelated filename."""
    bot, _ = _harness({"process_images": True, "process_audio": True, "audio_input_disabled_models": ["vision"]})
    bot.ai_provider = SimpleNamespace(model="vision")
    link = "https://cdn.example/photo.png"
    bot._fetch_public_payload = AsyncMock(return_value=(link, "audio/mpeg", b"sample"))
    bot._is_gif_page_url = DameCurieBot._is_gif_page_url
    bot._media_item = DameCurieBot._media_item
    bot._download_embed_media = DameCurieBot._download_embed_media.__get__(bot)
    media = asyncio.run(DameCurieBot._extract_linked_media(bot, _FakeMessage(link)))
    assert not media


@pytest.mark.parametrize("tool", [SeeImageTool, SeeVideoTool])
@pytest.mark.parametrize("suffix", ["png", "svg"])
def test_visual_tool_names_an_audio_response_when_audio_is_off(
    tool: type[SeeImageTool] | type[SeeVideoTool], suffix: str,
) -> None:
    """The final response type can disagree with the link extension."""
    bot, _ = _harness({"process_images": True, "process_audio": True, "audio_input_disabled_models": ["vision"]})
    bot.ai_provider = SimpleNamespace(model="vision")
    link = f"https://cdn.example/preview.{suffix}"
    bot._fetch_public_payload = AsyncMock(return_value=(link, "audio/mpeg", b"recording"))
    bot._is_gif_page_url = DameCurieBot._is_gif_page_url
    bot._media_item = DameCurieBot._media_item
    bot._download_embed_media = DameCurieBot._download_embed_media.__get__(bot)
    result = asyncio.run(tool(bot).execute(_FakeMessage(link), url=link))
    assert result == "Error: URL returned audio/mpeg. Direct audio input was off at download."


def test_skipped_audio_thumbnail_leaves_room_for_five_images() -> None:
    """An audio response to an image URL must not displace a usable picture."""
    bot, _ = _harness({"process_images": True, "process_audio": False})
    for name in ("_payload_attr_list", "_embed_text", "_embed_media_urls", "_media_item", "_is_gif_page_url"):
        setattr(bot, name, getattr(DameCurieBot, name))
    bot._download_embed_media = DameCurieBot._download_embed_media.__get__(bot)
    urls = [f"https://cdn.example/{n}.png" for n in range(6)]
    message = _FakeMessage("")
    message.embeds = [
        SimpleNamespace(image=SimpleNamespace(url=urls[n]), thumbnail=SimpleNamespace(url=urls[n + 1]))
        for n in range(0, 6, 2)
    ]
    bot._fetch_public_payload = AsyncMock(side_effect=[
        (url, "audio/mpeg", b"sound") if i == 1 else (url, "image/png", b"\x89PNG\r\n\x1a\n" + bytes([i]))
        for i, url in enumerate(urls)
    ])
    media = asyncio.run(DameCurieBot._extract_embeds(bot, message))
    images = [item["url"] for item in media if item["is_image"]]
    assert images == [urls[0], *urls[2:]]
    (skipped,) = [item for item in media if item.get("skipped")]
    assert skipped["url"] == urls[1] and "audio/mpeg" in skipped["skipped"] and not skipped["b64"]
