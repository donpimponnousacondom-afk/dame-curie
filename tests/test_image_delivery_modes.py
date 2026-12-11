import asyncio
import base64
import inspect
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import discord
import pytest

from bot_tools import ImageGeneratorTool, SendFileTool, SendMediaTool
from tool_schemas import TOOL_PARAMETERS, result_contract


PNG = b"\x89PNG\r\n\x1a\n" + b"\x00" * 16
CDN = "https://cdn.discordapp.com/attachments/10/20/image.png"


@pytest.fixture(params=[False, True], ids=["generation", "edit"])
def image_delivery(request, monkeypatch, tmp_path):
    editing = request.param
    config = SimpleNamespace(
        DAME_CURIE_SITE_DIR=str(tmp_path / "site"),
        DAME_CURIE_IMAGE_PUBLIC_BASE_URL="https://images.example.invalid",
        IMAGE_GEN_PROTOCOL="images",
        IMAGE_GEN_BASE_URL="https://images.example.invalid/v1",
        IMAGE_GEN_MODELS={"synthetic-image-a": "Illustrations"},
        IMAGE_GEN_MODEL="synthetic-image-a",
        IMAGE_GEN_QUALITY="low",
        IMAGE_GEN_TIMEOUT=300,
    )
    bot = SimpleNamespace(
        config=config,
        memory=SimpleNamespace(add_to_channel_memory=AsyncMock()),
        _current_progress_by_channel={},
    )
    tool = ImageGeneratorTool(bot)
    posted = SimpleNamespace(attachments=[SimpleNamespace(url=CDN)])
    message = SimpleNamespace(
        attachments=[], reply=AsyncMock(return_value=posted),
        channel=SimpleNamespace(id=42, send=AsyncMock(return_value=posted)),
    )
    response = MagicMock(status=200, headers={"Content-Type": "image/png"})
    response.__aenter__ = AsyncMock(return_value=response)
    response.__aexit__ = AsyncMock(return_value=None)
    encoded = base64.b64encode(PNG).decode()
    payload = {"data": [{"b64_json": encoded}]}
    response.text = AsyncMock(return_value=json.dumps(payload))
    session = MagicMock()
    session.get.return_value = response
    session.post.return_value = response
    monkeypatch.setattr("bot_tools._get_shared_session", AsyncMock(return_value=session))
    monkeypatch.setattr("bot_tools._read_response_limited", AsyncMock(return_value=PNG))
    signal = MagicMock()
    monkeypatch.setattr(tool, "_signal_streaming", signal)
    return SimpleNamespace(
        tool=tool, message=message, session=session, response=response,
        signal=signal, site=tmp_path / "site", editing=editing,
        reference="data:image/png;base64," + encoded if editing else None,
    )


def test_default_persistence_failure_is_not_delivery_or_regeneration(image_delivery, tmp_path):
    case = image_delivery
    blocked = tmp_path / "not-a-directory"
    blocked.write_bytes(b"synthetic blocker")
    case.tool.bot.config.DAME_CURIE_SITE_DIR = str(blocked)
    result = asyncio.run(case.tool.execute(case.message, prompt="a red fox", image=case.reference))
    assert result.startswith("Error:")
    assert "saving the local/public copy failed" in result
    assert "NOT sent" in result
    assert "not retried" in result
    assert "do not automatically repeat image generation" in result
    assert "__IMAGE_SENT__" not in result
    case.message.channel.send.assert_not_awaited()
    case.message.reply.assert_not_awaited()
    case.tool.bot.memory.add_to_channel_memory.assert_not_awaited()
    assert case.session.get.call_count + case.session.post.call_count == 1


def test_upload_failure_has_no_success_marker_and_keeps_generated_file(image_delivery):
    case = image_delivery
    case.message.channel.send.side_effect = discord.Forbidden(
        SimpleNamespace(status=403, reason="Forbidden"), "Missing Permissions",
    )
    result = asyncio.run(case.tool.execute(case.message, prompt="a red fox", image=case.reference, auto_send=True))
    assert result.startswith("Error:")
    assert "__IMAGE_SENT__" not in result
    paths = list(case.site.glob("_images/*.png"))
    assert len(paths) == 1
    assert paths[0].read_bytes() == PNG
    assert paths[0].with_suffix(".txt").read_bytes() == b"a red fox"
    assert set(case.site.glob("_images/*")) == {paths[0], paths[0].with_suffix(".txt")}
    case.message.channel.send.assert_awaited_once()
    assert case.session.get.call_count + case.session.post.call_count == 1


@pytest.fixture(params=["inline", "path", "media"])
def caption_delivery(request, monkeypatch, tmp_path):
    config = SimpleNamespace(DAME_CURIE_SITE_DIR=str(tmp_path))
    bot = SimpleNamespace(config=config)
    posted = SimpleNamespace(attachments=[SimpleNamespace(url=CDN)])
    message = SimpleNamespace(
        reply=AsyncMock(return_value=posted),
        channel=SimpleNamespace(id=42, send=AsyncMock(return_value=posted)),
    )
    path = tmp_path / "image.png"
    path.write_bytes(PNG)
    tool = SendMediaTool(bot) if request.param == "media" else SendFileTool(bot)
    arguments = {
        "inline": {"filename": "image.png", "content": base64.b64encode(PNG).decode(), "encoding": "base64"},
        "path": {"path": str(path)},
        "media": {"url": "https://images.example.invalid/image.png"},
    }[request.param]
    response = MagicMock(status=200)
    response.__aenter__ = AsyncMock(return_value=response)
    response.__aexit__ = AsyncMock(return_value=None)
    session = MagicMock()
    session.get.return_value = response
    monkeypatch.setattr("bot_tools._is_safe_url", lambda url: True)
    monkeypatch.setattr("bot_tools._get_shared_session", AsyncMock(return_value=session))
    monkeypatch.setattr("bot_tools._read_response_limited", AsyncMock(return_value=PNG))
    return SimpleNamespace(tool=tool, message=message, arguments=arguments, session=session)


@pytest.mark.parametrize("extra", [0, 1])
def test_caption_limits_never_split_into_extra_messages(caption_delivery, extra):
    case = caption_delivery
    caption = "x" * (2000 + extra)
    result = asyncio.run(case.tool.execute(case.message, caption=caption, **case.arguments))
    if extra:
        assert result.startswith("Error:")
        assert "__CAPTION_SENT__" not in result
        case.message.reply.assert_not_awaited()
        case.session.get.assert_not_called()
    else:
        assert "__CAPTION_SENT__" in result
        case.message.reply.assert_awaited_once()
        assert case.message.reply.await_args.kwargs["content"] == caption
    case.message.channel.send.assert_not_awaited()


def test_caption_failure_has_no_delivery_markers(caption_delivery):
    case = caption_delivery
    case.message.reply.side_effect = discord.Forbidden(
        SimpleNamespace(status=403, reason="Forbidden"), "Missing Permissions",
    )
    result = asyncio.run(case.tool.execute(case.message, caption="A fox.", **case.arguments))
    assert result.startswith("Error")
    assert "__CAPTION_SENT__" not in result
    assert "__FILE_SENT__" not in result
    assert "__MEDIA_SENT__" not in result
    case.message.reply.assert_awaited_once()
    case.message.channel.send.assert_not_awaited()


def test_send_file_missing_reply_parent_keeps_caption_in_fallback_post():
    posted = SimpleNamespace(attachments=[SimpleNamespace(url=CDN)])
    message = SimpleNamespace(
        reply=AsyncMock(side_effect=discord.NotFound(
            SimpleNamespace(status=404, reason="Not Found"), {"code": 10008, "message": "Unknown Message"},
        )),
        channel=SimpleNamespace(send=AsyncMock(return_value=posted)),
    )
    result = asyncio.run(SendFileTool(None).execute(
        message, filename="note.txt", content="note", caption="Your note.",
    ))
    assert result.startswith("__FILE_SENT__")
    assert result.endswith("\n__CAPTION_SENT__")
    message.channel.send.assert_awaited_once()
    assert message.channel.send.await_args.kwargs["content"] == "Your note."
    assert message.channel.send.await_args.kwargs["file"].fp.getvalue() == b"note"


def test_image_schema_and_prompt_describe_conditional_delivery():
    parameters = TOOL_PARAMETERS["image_generator"]
    auto_send = parameters["properties"]["auto_send"]
    assert auto_send["type"] == "boolean"
    assert auto_send["default"] is False
    assert "auto_send" not in parameters.get("required", [])
    assert inspect.signature(ImageGeneratorTool.execute).parameters["auto_send"].default is False
    description = ImageGeneratorTool(None).get_description()
    assert "By default" in description
    assert "send_file(path=..., caption=...)" in description
    assert "__IMAGE_SENT__" in description
    assert "auto_send=true" in result_contract("image_generator")
