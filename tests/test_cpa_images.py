import asyncio
import base64
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import aiohttp
import pytest

from bot_tools import (
    ImageGeneratorTool,
    _get_shared_session,
    close_shared_session,
)


PNG = b"\x89PNG\r\n\x1a\n" + b"\x00" * 16
IMAGE_URI = "data:image/png;base64," + base64.b64encode(PNG).decode()
CDN = "https://cdn.discordapp.com/attachments/10/20/image.png"
PERMANENT = "https://images.example.invalid/image.png"


@pytest.fixture
def native_image(monkeypatch):
    config = SimpleNamespace(
        OPENAI_BASE_URL="https://chat.example.invalid/v1",
        OPENAI_API_KEY="synthetic-chat-key",
        OPENAI_MODEL="synthetic-chat-model",
        OPENAI_EXTRA_HEADERS={"X-Chat-Secret": "synthetic-chat-only"},
        OPENAI_EXTRA_BODY={"provider": {"only": ["synthetic-chat-provider"]}},
        IMAGE_GEN_PROTOCOL="images",
        IMAGE_GEN_BASE_URL="http://127.0.0.1:8317/v1",
        IMAGE_GEN_API_KEY="synthetic-native-key",
        IMAGE_GEN_MODELS={"synthetic-image-a": "Illustration", "synthetic-image-b": "Editing"},
        IMAGE_GEN_MODEL="synthetic-image-a",
        IMAGE_GEN_QUALITY="low",
        IMAGE_GEN_TIMEOUT=300,
    )
    tool = ImageGeneratorTool(SimpleNamespace(
        config=config,
        memory=SimpleNamespace(add_to_channel_memory=AsyncMock()),
        _current_progress_by_channel={},
    ))
    message = SimpleNamespace(
        attachments=[],
        channel=SimpleNamespace(
            id=42,
            send=AsyncMock(return_value=SimpleNamespace(
                attachments=[SimpleNamespace(url=CDN + "?ex=abc&hm=123")],
            )),
        ),
    )
    response = MagicMock(status=200)
    response.__aenter__ = AsyncMock(return_value=response)
    response.__aexit__ = AsyncMock(return_value=None)
    response.text = AsyncMock(return_value=json.dumps({
        "data": [{"b64_json": base64.b64encode(PNG).decode()}],
        "quality": "low",
        "size": "unexpected-provider-size",
    }))
    session = MagicMock()
    session.post.return_value = response
    get_session = AsyncMock(return_value=session)
    monkeypatch.setattr("bot_tools._get_shared_session", get_session)
    persist = MagicMock(return_value=("/synthetic/image.png", PERMANENT))
    monkeypatch.setattr("bot_tools._persist_public_image", persist)
    return SimpleNamespace(
        tool=tool, message=message, session=session, get_session=get_session,
        persist=persist,
    )


@pytest.mark.parametrize("base", [None, "", "   ", "/"])
def test_native_missing_base_never_uses_chat_configuration(native_image, base):
    case = native_image
    if base is None:
        delattr(case.tool.bot.config, "IMAGE_GEN_BASE_URL")
    else:
        case.tool.bot.config.IMAGE_GEN_BASE_URL = base
    result = asyncio.run(case.tool.execute(case.message, auto_send=True, prompt="a red fox"))
    assert result.startswith("Error:")
    assert "IMAGE_GEN_BASE_URL" in result
    case.get_session.assert_not_awaited()
    case.message.channel.send.assert_not_awaited()


@pytest.mark.parametrize("mode", ["protocol", "model", "quality", "extra-model", "extra-quality", "extra-prompt"])
def test_unknown_image_protocol_fails_before_requests(native_image, mode):
    case = native_image
    arguments = {}
    if mode == "protocol":
        case.tool.bot.config.IMAGE_GEN_PROTOCOL = "typo"
    elif mode in {"model", "quality"}:
        arguments[mode] = "unconfigured"
    else:
        case.tool.bot.config.IMAGE_GEN_EXTRA_BODY = {mode.removeprefix("extra-"): "conflicting"}
    result = asyncio.run(case.tool.execute(case.message, auto_send=True, prompt="a red fox", **arguments))
    assert result.startswith("Error:")
    assert "IMAGE_GEN_PROTOCOL" in result if mode == "protocol" else ("match" in result or "conflicts" in result)
    case.get_session.assert_not_awaited()


@pytest.mark.parametrize("body", [
    "<html>lost response</html>", "null", "[]", "{}",
    '{"data":[]}', '{"data":[{}]}', '{"data":[{"b64_json":""}]}',
    '{"data":[{"b64_json":"!invalid!"}]}', '{"data":[{"b64_json":null}]}',
    '{"data":[{"url":"https://example.invalid/image.png"}]}',
    '{"choices":[{"message":{"content":"not an image"}}]}',
])
def test_unusable_native_response_is_not_retried_or_sent_to_chat(native_image, body):
    case = native_image
    case.session.post.return_value.text.return_value = body
    result = asyncio.run(case.tool.execute(case.message, auto_send=True, prompt="a red fox"))
    assert result.startswith("Error:")
    assert "may have been billed" not in result
    assert "not retried" in result
    assert "do not automatically repeat" in result
    case.session.post.assert_called_once()
    case.session.get.assert_not_called()
    case.message.channel.send.assert_not_awaited()
    case.persist.assert_not_called()


@pytest.mark.parametrize("error", [TimeoutError, ConnectionError, aiohttp.ClientPayloadError])
@pytest.mark.parametrize("stage", ["__aenter__", "text"])
def test_native_transport_failure_is_not_retried(native_image, error, stage):
    case = native_image
    getattr(case.session.post.return_value, stage).side_effect = error("private transport detail")
    result = asyncio.run(case.tool.execute(case.message, auto_send=True, prompt="a red fox"))
    assert result.startswith("Error:")
    assert "may have been billed" not in result
    assert "not retried" in result
    assert "private transport" not in result
    case.session.post.assert_called_once()
    case.session.get.assert_not_called()
    case.message.channel.send.assert_not_awaited()


def test_native_cancellation_never_retries(native_image):
    case = native_image
    case.session.post.return_value.__aenter__.side_effect = asyncio.CancelledError
    with pytest.raises(asyncio.CancelledError):
        asyncio.run(case.tool.execute(case.message, auto_send=True, prompt="a red fox"))
    case.session.post.assert_called_once()
    case.message.channel.send.assert_not_awaited()


@pytest.mark.parametrize("image", [None, "", [], "[]"])
def test_native_auto_attachments_keep_four_reference_limit(native_image, monkeypatch, image):
    case = native_image
    case.message.attachments = [SimpleNamespace(
        url=f"https://example.invalid/{index}.png", content_type="image/png", filename="input.png",
    ) for index in range(6)]
    load = AsyncMock(return_value=(PNG, ""))
    monkeypatch.setattr(case.tool, "_load_one", load)
    result = asyncio.run(case.tool.execute(case.message, auto_send=True, prompt="combine these", image=image))
    if image is None:
        assert load.await_count == 4
        assert case.session.post.call_args.kwargs["json"]["images"] == [{"image_url": IMAGE_URI}] * 4
        assert "from 4 input images" in result
        assert case.session.post.call_args.args[0].endswith("/images/edits")
    else:
        load.assert_not_awaited()
        assert "images" not in case.session.post.call_args.kwargs["json"]
        assert "Image generated" in result
        assert case.session.post.call_args.args[0].endswith("/images/generations")
    case.session.post.assert_called_once()


@pytest.mark.parametrize("allowed", [False, True])
@pytest.mark.parametrize("linked", [False, True])
def test_native_local_reference_reads_any_local_image_path(native_image, tmp_path, allowed, linked):
    case = native_image
    case.tool.bot.config.DAME_CURIE_SITE_DIR = str(tmp_path / "site")
    directory = tmp_path / "site" / "_images" if allowed else tmp_path / "outside"
    directory.mkdir(parents=True)
    reference = directory / "reference.png"
    reference.write_bytes(PNG)
    if linked:
        image_dir = tmp_path / "site" / "_images"
        image_dir.mkdir(parents=True, exist_ok=True)
        alias = image_dir / "linked.png"
        alias.symlink_to(reference)
        reference = alias
    result = asyncio.run(case.tool.execute(case.message, prompt="edit", image=str(reference)))
    # Root, 2026-10-31: any file the bot can read can be a reference, inside
    # or outside the image directory. A file that is not an image is refused.
    assert not result.startswith("Error")
    assert case.session.post.call_args.kwargs["json"]["images"] == [{"image_url": IMAGE_URI}]
    notes = directory / "notes.txt"
    notes.write_text("not an image")
    refused = asyncio.run(case.tool.execute(case.message, prompt="edit", image=str(notes)))
    assert "not an image file" in refused
    assert case.session.post.call_count == 1


def test_native_local_reference_retains_file_size_limit(native_image, tmp_path, monkeypatch):
    case = native_image
    case.tool.bot.config.DAME_CURIE_SITE_DIR = str(tmp_path)
    directory = tmp_path / "_images"
    directory.mkdir()
    reference = directory / "reference.png"
    reference.write_bytes(PNG)
    monkeypatch.setattr("bot_tools.os.path.getsize", lambda path: case.tool.MAX_INPUT_BYTES + 1)
    result = asyncio.run(case.tool.execute(case.message, prompt="edit", image=str(reference)))
    assert "file too large" in result
    case.session.post.assert_not_called()


def test_native_remote_reference_refuses_redirect(native_image):
    case = native_image
    case.session.get.return_value = case.session.post.return_value
    case.session.get.return_value.status = 302
    result = asyncio.run(case.tool.execute(case.message, prompt="edit", image="https://images.example.invalid/ref.png"))
    assert "redirects; pass the direct image URL" in result
    assert case.session.get.call_args.kwargs["allow_redirects"] is False
    case.session.post.assert_not_called()


def test_native_remote_reference_retains_byte_limit(native_image, monkeypatch):
    case = native_image
    case.session.get.return_value = case.session.post.return_value
    read_image = AsyncMock(return_value=PNG)
    monkeypatch.setattr("bot_tools._read_response_limited", read_image)
    result = asyncio.run(case.tool.execute(case.message, prompt="edit", image="https://images.example.invalid/ref.png"))
    assert not result.startswith("Error")
    read_image.assert_awaited_once_with(case.session.get.return_value, case.tool.MAX_INPUT_BYTES)
    assert case.session.post.call_args.kwargs["json"]["images"] == [{"image_url": IMAGE_URI}]


@pytest.mark.parametrize("options", [{}, {"response_format": "b64_json", "output_format": "png", "n": 1}])
@pytest.mark.parametrize("status", [200, 301, 302, 303, 307, 308])
def test_real_native_transport_accepts_configured_loopback_endpoint(native_image, monkeypatch, options, status):
    case = native_image
    case.tool.bot.config.IMAGE_GEN_QUALITY = None
    case.tool.bot.config.IMAGE_GEN_EXTRA_BODY = options
    original = dict(options)
    received = []
    monkeypatch.setattr("bot_tools._get_shared_session", _get_shared_session)

    async def respond(reader, writer):
        headers = await reader.readuntil(b"\r\n\r\n")
        length = next((int(line.split(b":", 1)[1]) for line in headers.split(b"\r\n")
                       if line.lower().startswith(b"content-length:")), 0)
        received.append((headers, json.loads(await reader.readexactly(length)) if length else None))
        body = json.dumps({"data": [{"b64_json": base64.b64encode(PNG).decode()}]}).encode()
        writer.write(f"HTTP/1.1 {status} Synthetic\r\nLocation: /unconfigured-target\r\nContent-Type: application/json\r\nContent-Length: ".encode()
                     + str(len(body)).encode() + b"\r\nConnection: close\r\n\r\n" + body)
        await writer.drain()
        writer.close()
        await writer.wait_closed()

    async def generate():
        await close_shared_session()
        server = await asyncio.start_server(respond, "127.0.0.1", 0)
        async with server:
            port = server.sockets[0].getsockname()[1]
            case.tool.bot.config.IMAGE_GEN_BASE_URL = f"http://127.0.0.1:{port}/v1?region=private"
            result = await case.tool.execute(case.message, auto_send=True, prompt="synthetic local image")
        await close_shared_session()
        return result

    result = asyncio.run(generate())
    assert result.startswith("Error") is (status != 200)
    assert len(received) == 1
    headers, payload = received[0]
    assert headers.startswith(b"POST /v1/images/generations?region=private HTTP/1.1\r\n")
    assert b"Authorization: Bearer synthetic-native-key\r\n" in headers
    assert b"synthetic-chat" not in headers
    assert payload == {"model": "synthetic-image-a", "prompt": "synthetic local image", **options}
    assert options == original
    assert case.message.channel.send.await_count == (1 if status == 200 else 0)
