import asyncio

from bot_tools import YouTubeTool


def test_url_kind_channel_videos_page():
    assert (
        YouTubeTool._url_kind("https://www.youtube.com/@xehanortvp/videos")
        == "channel"
    )
    assert YouTubeTool._url_kind("https://www.youtube.com/@xehanortvp") == "channel"
    assert (
        YouTubeTool._url_kind("https://www.youtube.com/channel/UC1234567890123456789012")
        == "channel"
    )


def test_url_kind_video_and_playlist():
    assert YouTubeTool._url_kind("https://youtu.be/dQw4w9WgXcQ") == "video"
    assert (
        YouTubeTool._url_kind("https://www.youtube.com/watch?v=dQw4w9WgXcQ") == "video"
    )
    assert (
        YouTubeTool._url_kind("https://www.youtube.com/shorts/dQw4w9WgXcQ") == "video"
    )
    assert (
        YouTubeTool._url_kind(
            "https://www.youtube.com/playlist?list=PLabcdefghijklmnopqrstuvwx"
        )
        == "playlist"
    )


def test_extract_handle_and_channel_id():
    assert YouTubeTool._extract_youtube_url("@xehanortvp") == (
        "https://www.youtube.com/@xehanortvp/videos"
    )
    assert YouTubeTool._extract_youtube_url("@xehanortvp/shorts") == (
        "https://www.youtube.com/@xehanortvp/shorts"
    )
    cid = "UC1234567890123456789012"
    assert YouTubeTool._extract_youtube_url(cid) == (
        f"https://www.youtube.com/channel/{cid}/videos"
    )


def test_normalize_list_url_adds_videos_tab():
    out = YouTubeTool._normalize_list_url(
        "https://www.youtube.com/@xehanortvp", "channel"
    )
    assert out.endswith("/@xehanortvp/videos")
    already = YouTubeTool._normalize_list_url(
        "https://www.youtube.com/@xehanortvp/shorts", "channel"
    )
    assert already.endswith("/@xehanortvp/shorts")


def test_execute_lists_channel_instead_of_transcript():
    YouTubeTool._result_cache.clear()
    tool = YouTubeTool(bot=None)
    payload = {
        "title": "Xehanort - Videos",
        "channel": "Xehanort",
        "entries": [
            {"id": "mnLCbYNBZps", "title": "Vogel im kafig", "duration": 233},
        ],
    }

    async def fake_dump(url, limit):
        assert "/videos" in url
        assert limit == 5
        return payload

    tool._dump_playlist = fake_dump  # type: ignore[method-assign]

    async def run():
        return await tool.execute(
            message=None,  # type: ignore[arg-type]
            url="https://www.youtube.com/@xehanortvp/videos",
            limit=5,
        )

    out = asyncio.run(run())
    assert "Type: channel" in out
    assert "Vogel im kafig" in out
    assert "Transcript:" not in out


def test_execute_search_query_uses_ytsearch():
    YouTubeTool._result_cache.clear()
    tool = YouTubeTool(bot=None)
    seen = {}

    async def fake_dump(url, limit):
        seen["url"] = url
        seen["limit"] = limit
        return {
            "title": "ytsearch",
            "entries": [{"id": "abc123xyz", "title": "hit"}],
        }

    tool._dump_playlist = fake_dump  # type: ignore[method-assign]
    out = asyncio.run(tool.execute(message=None, query="piano gardens"))  # type: ignore[arg-type]
    assert seen["url"].startswith("ytsearch")
    assert "piano gardens" in seen["url"]
    assert "hit" in out
    assert "Type: search" in out


def test_caption_token_limit_covers_unicode_and_its_notice() -> None:
    """A small caption budget includes its omission marker and preserves the title."""
    from unittest.mock import AsyncMock

    from context_tokens import token_count
    from tool_schemas import TOOL_PARAMETERS

    tool = YouTubeTool(bot=None)
    tool._video_info = AsyncMock(return_value={"title": "Synthetic"})
    tool._download_transcript = AsyncMock(return_value="第一幕 🦆 scène " * 300)
    tool._extract_frames = AsyncMock(return_value=[])
    tool._thumbnail_image = AsyncMock(return_value="")
    link = "https://youtu.be/dQw4w9WgXcQ"
    schema = TOOL_PARAMETERS["youtube"]["properties"]
    assert "max_transcript_tokens" in schema and "max_transcript_chars" not in schema
    for setting in ({"max_transcript_chars": 256}, {"max_transcript_tokens": 0}):
        error = asyncio.run(tool.execute(message=None, url=link, **setting))
        assert error.startswith("Error:") and "max_transcript_tokens" in error
    tool._download_transcript.assert_not_awaited()
    result = asyncio.run(tool.execute(message=None, url=link, max_transcript_tokens=256))
    prefix, _, body = result.partition("Transcript:\n")
    assert "Title: Synthetic" in prefix
    assert body.startswith("第一幕 🦆") and body.endswith("(transcript truncated)")
    assert token_count(body) <= 256 and "\ufffd" not in body
