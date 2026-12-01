"""Discord forwards put the original text/media on message_snapshots."""

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from bot import DameCurieBot
from utils import (
    iter_message_snapshots,
    message_combined_content,
    message_has_visible_payload,
    message_reference_is_forward,
    render_discord_context_text,
)


def _forward_type():
    return SimpleNamespace(name="forward", value=1)


def _snapshot(*, content="", attachments=None, embeds=None, stickers=None):
    return SimpleNamespace(
        content=content,
        attachments=list(attachments or []),
        embeds=list(embeds or []),
        stickers=list(stickers or []),
        components=[],
        poll=None,
        type="MessageType.default",
    )


def _forwarded_message(
    *,
    content="",
    snapshot=None,
    mentions=None,
    author_id=99,
    channel=None,
    resolved=None,
):
    snap = snapshot or _snapshot(content="original caption")
    return SimpleNamespace(
        id=55,
        content=content,
        attachments=[],
        embeds=[],
        stickers=[],
        components=[],
        poll=None,
        mentions=list(mentions or []),
        author=SimpleNamespace(id=author_id, display_name="Alice", bot=False),
        channel=channel or SimpleNamespace(id=9, __class__=object),
        guild=None,
        message_snapshots=[snap],
        reference=SimpleNamespace(
            type=_forward_type(),
            resolved=resolved,
            message_id=88,
            channel_id=77,
            guild_id=66,
        ),
        flags=SimpleNamespace(forwarded=True),
        type="MessageType.default",
        created_at=None,
    )


def test_snapshot_helpers_see_forwarded_text_and_files():
    att = SimpleNamespace(filename="cat.png", content_type="image/png")
    msg = _forwarded_message(
        snapshot=_snapshot(content="look at this cat", attachments=[att])
    )
    assert message_reference_is_forward(msg) is True
    assert message_has_visible_payload(msg) is True
    assert iter_message_snapshots(msg)[0].content == "look at this cat"
    assert message_combined_content(msg) == "look at this cat"


def test_comment_plus_forward_keeps_both_texts():
    msg = _forwarded_message(
        content="what is this",
        snapshot=_snapshot(content="original caption"),
    )
    assert message_combined_content(msg) == "what is this\noriginal caption"


def test_context_text_includes_forwarded_caption_and_image():
    att = SimpleNamespace(
        filename="shot.png",
        content_type="image/png",
        duration=None,
        waveform=None,
        url="https://cdn.discordapp.com/attachments/1/2/shot.png?ex=1",
    )
    msg = _forwarded_message(
        snapshot=_snapshot(content="the secret photo", attachments=[att])
    )
    rendered = render_discord_context_text(msg)
    assert "forwarded message" in rendered
    assert "the secret photo" in rendered
    # The URL stays in history, so a later turn can fetch the file again.
    assert "[image: shot.png] https://cdn.discordapp.com/attachments/1/2/shot.png?ex=1" in rendered
    assert "#77" in rendered


def test_silent_image_forward_is_not_an_empty_message():
    att = SimpleNamespace(
        filename="pic.jpg",
        content_type="image/jpeg",
        duration=None,
        waveform=None,
    )
    msg = _forwarded_message(snapshot=_snapshot(attachments=[att]))
    assert not msg.content
    assert not msg.attachments
    assert message_has_visible_payload(msg) is True
    rendered = render_discord_context_text(msg)
    assert "forwarded message" in rendered
    assert "pic.jpg" in rendered


def test_forward_of_dame_curie_is_not_a_reply_ping():
    bot = SimpleNamespace(user=SimpleNamespace(id=1), _message_snapshots={})
    original = SimpleNamespace(id=88, author=bot.user, content="I said this")
    msg = _forwarded_message(resolved=original)
    assert DameCurieBot._directly_addressed(bot, msg) is False
    assert DameCurieBot._reply_parent(bot, msg) is None
    assert DameCurieBot._reply_meta_from_message(bot, msg) == {}


def test_mention_plus_forward_still_addresses_dame_curie():
    bot = SimpleNamespace(user=SimpleNamespace(id=1), _message_snapshots={})
    bot._directly_addressed = DameCurieBot._directly_addressed.__get__(bot)
    bot._content_without_self_mention = DameCurieBot._content_without_self_mention.__get__(
        bot
    )
    msg = _forwarded_message(mentions=[bot.user], content=f"<@{bot.user.id}>")
    assert DameCurieBot._directly_addressed(bot, msg) is True
    assert DameCurieBot._is_bare_ping(bot, msg) is False


def test_bare_ping_with_forwarded_image_is_not_empty():
    bot = SimpleNamespace(user=SimpleNamespace(id=1), _message_snapshots={})
    bot._directly_addressed = DameCurieBot._directly_addressed.__get__(bot)
    bot._content_without_self_mention = DameCurieBot._content_without_self_mention.__get__(
        bot
    )
    att = SimpleNamespace(filename="x.png", content_type="image/png")
    msg = _forwarded_message(
        content=f"<@{bot.user.id}>",
        mentions=[bot.user],
        snapshot=_snapshot(attachments=[att]),
    )
    assert DameCurieBot._is_bare_ping(bot, msg) is False


def test_reply_to_a_forward_still_resolves_the_wrapper():
    bot = SimpleNamespace(user=SimpleNamespace(id=1), _message_snapshots={})
    forwarded = _forwarded_message()
    reply = SimpleNamespace(
        author=SimpleNamespace(id=99, display_name="Alice"),
        content="what is that",
        mentions=[],
        channel=SimpleNamespace(id=9, __class__=object),
        reference=SimpleNamespace(resolved=forwarded, message_id=forwarded.id),
        guild=None,
    )
    assert DameCurieBot._reply_parent(bot, reply) is forwarded


def _media_bot():
    async def _no_stickers(_message, _max_size):
        return []

    bot = SimpleNamespace(
        _control={"process_images": True, "process_audio": False},
        config=SimpleNamespace(ENABLE_VIDEO_INPUT=True),
        _payload_attr_list=DameCurieBot._payload_attr_list,
        _media_item=DameCurieBot._media_item,
        _extract_sticker_emoji_media=_no_stickers,
        _media_link_refs=DameCurieBot._media_link_refs,
        _LINK_IMAGE_EXTS=DameCurieBot._LINK_IMAGE_EXTS,
        _LINK_AUDIO_EXTS=DameCurieBot._LINK_AUDIO_EXTS,
        _LINK_VIDEO_EXTS=DameCurieBot._LINK_VIDEO_EXTS,
        _recent_users={},
    )
    bot._max_media_bytes = DameCurieBot._max_media_bytes.__get__(bot)
    bot._read_attachment_bytes = DameCurieBot._read_attachment_bytes.__get__(bot)
    return bot


@pytest.mark.parametrize(
    ("filename", "content_type", "declared_size", "payload", "accepted", "read_count"),
    [
        ("cat.png", "image/png", 4, b"\x89PNG", True, 1),
        ("cat.png", "image/png", 1, b"\x89PNGX", False, 1),
    ],
)
def test_extract_media_reads_forwarded_attachments(
    filename, content_type, declared_size, payload, accepted, read_count, monkeypatch
):
    class _Att:
        async def read(self):
            self.read_count += 1
            return payload

    if filename == "cat.png" and not accepted:
        monkeypatch.setattr(
            "bot.image_mime",
            lambda *_args: pytest.fail("oversized image reached MIME detection"),
        )
    bot = _media_bot()
    bot._max_media_bytes = lambda: 4
    attachment = _Att()
    attachment.filename = filename
    attachment.content_type = content_type
    attachment.size = declared_size
    attachment.url = f"https://cdn.discordapp.com/{filename}"
    attachment.read_count = 0
    msg = _forwarded_message(snapshot=_snapshot(attachments=[attachment]))
    images, media = asyncio.run(DameCurieBot._extract_media(bot, msg))
    assert bool(images) is accepted
    assert attachment.read_count == read_count
    assert media[0]["filename"] == "cat.png"
    if accepted:
        assert media[0]["source"] == "forward"
    else:
        # She sees the failed download and its cause (root, 1 December 2026).
        assert media[0]["error"] == "ValueError: attachment exceeds its byte limit"


@pytest.mark.parametrize(
    ("filename", "content_type"),
    [("notes.txt", "text/plain"), ("bundle.zip", "image/png")],
)
def test_a_forwarded_file_is_a_link_and_is_not_read(filename, content_type):
    class _Att:
        async def read(self):
            pytest.fail("a forwarded file was downloaded")

    attachment = _Att()
    attachment.filename = filename
    attachment.content_type = content_type
    attachment.size = 512 * 1024 + 1
    attachment.url = f"https://cdn.discordapp.com/{filename}"
    msg = _forwarded_message(snapshot=_snapshot(attachments=[attachment]))
    images, media = asyncio.run(DameCurieBot._extract_media(_media_bot(), msg))
    assert images == []
    assert [(m["filename"], m["is_file"], m["size"], m["url"], m["source"]) for m in media] == [
        (filename, True, 512 * 1024 + 1, attachment.url, "forward")
    ]


def test_extract_media_fetches_snapshot_attachment_without_read(monkeypatch):
    png = b"\x89PNG\r\n\x1a\n" + b"\x00" * 8

    class _Resp:
        status = 200

        async def __aenter__(self):
            return self

        async def __aexit__(self, *_a):
            return None

    class _Session:
        def get(self, url, **_kwargs):
            assert "cdn.discordapp.com" in url
            return _Resp()

    async def fake_session():
        return _Session()

    async def fake_limited(_resp, _max_bytes):
        return png

    monkeypatch.setattr("bot._get_shared_session", fake_session)
    monkeypatch.setattr("bot._read_response_limited", fake_limited)

    bot = _media_bot()
    att = SimpleNamespace(
        filename="cat.png",
        content_type="image/png",
        size=4,
        url="https://cdn.discordapp.com/cat.png",
    )
    msg = _forwarded_message(snapshot=_snapshot(attachments=[att]))
    images, media = asyncio.run(DameCurieBot._extract_media(bot, msg))
    assert images
    assert media[0]["filename"] == "cat.png"
    assert media[0]["source"] == "forward"


def test_linked_media_and_embeds_come_from_snapshots(monkeypatch):
    bot = _media_bot()
    msg = _forwarded_message(
        snapshot=_snapshot(
            content="https://cdn.example.com/x.png",
            embeds=[SimpleNamespace(title="preview", url="https://example.com")],
        )
    )
    assert DameCurieBot._message_carries_media(bot, msg) is True
    refs = DameCurieBot._media_link_refs(message_combined_content(msg))
    assert refs and refs[0][0].endswith("/x.png")
    embeds = DameCurieBot._payload_attr_list(msg, "embeds", 8)
    assert embeds and embeds[0].title == "preview"

    archive_url = "https://cdn.example.com/x.zip"
    monkeypatch.setattr("bot._is_safe_url", lambda _url: True)
    bot._fetch_public_payload = AsyncMock(
        return_value=(archive_url, "image/png", b"\x89PNG")
    )
    bot._is_gif_page_url = lambda _url: False
    downloaded = asyncio.run(
        DameCurieBot._download_embed_media(bot, archive_url, "x.zip", 4, 1)
    )
    assert downloaded is None
    bot._fetch_public_payload.assert_awaited_once_with(archive_url, 4)


def test_reply_media_id_sees_snapshot_media_on_parent():
    parent = _forwarded_message(
        snapshot=_snapshot(
            attachments=[SimpleNamespace(filename="a.png", content_type="image/png")]
        )
    )
    reply = SimpleNamespace(
        reference=SimpleNamespace(resolved=parent, message_id=parent.id)
    )
    assert DameCurieBot._reply_media_message_id(reply) == parent.id


def test_memory_content_includes_forwarded_attachment_name():
    bot = _media_bot()
    att = SimpleNamespace(filename="secret.png", content_type="image/png")
    msg = _forwarded_message(snapshot=_snapshot(content="peek", attachments=[att]))
    text = DameCurieBot._message_memory_content(bot, msg)
    assert "secret.png" in text
    assert "peek" in text
    assert "forwarded message" in text
