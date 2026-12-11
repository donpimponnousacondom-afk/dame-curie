import asyncio
import base64
import json
import logging
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

import bot_tools
import error_reporting
from bot_tools import ImageGeneratorTool


PNG = b"\x89PNG\r\n\x1a\n" + b"\x00" * 16
LOCAL = "https://images.example.invalid"
CDN = "https://cdn.example.invalid/image.png"
KEY = "synthetic/key+credential"
PROMPT = " \n\t" + '火 dragon 🐉 - café e\u0301 "glass" \\ moon\n' * 100 + "FULL PROMPT TAIL \t\n"
REVISION = "Provider revision is not the submitted prompt."
PROFILES = ["generation", "edit"]


def response_for(profile, image_bytes, ext="png"):
    encoded = base64.b64encode(image_bytes).decode()
    payload = {"data": [{"b64_json": encoded, "revised_prompt": REVISION}]}
    response = MagicMock(status=200, headers={"Content-Type": f"image/{ext}"})
    response.__aenter__ = AsyncMock(return_value=response)
    response.__aexit__ = AsyncMock(return_value=None)
    response.text = AsyncMock(return_value=json.dumps(payload))

    async def chunks(size):
        yield image_bytes

    response.content.iter_chunked = chunks
    return response


@pytest.fixture(params=PROFILES)
def image_case(request, monkeypatch, tmp_path, caplog):
    profile = request.param
    root = tmp_path / "site"
    config = SimpleNamespace(
        DAME_CURIE_SITE_DIR=str(root), DAME_CURIE_IMAGE_PUBLIC_BASE_URL=LOCAL,
        DAME_CURIE_SITE_PUBLIC_BASE_URL="https://redroom.zombiedawn.net/dame",
        IMAGE_GEN_PROTOCOL="images",
        IMAGE_GEN_BASE_URL="https://images.example.invalid/v1", IMAGE_GEN_API_KEY=KEY,
        IMAGE_GEN_MODELS={"synthetic-image-a": "Illustrations"},
        IMAGE_GEN_MODEL="synthetic-image-a", IMAGE_GEN_QUALITY="low", IMAGE_GEN_TIMEOUT=90,
    )
    bot = SimpleNamespace(
        config=config, memory=SimpleNamespace(add_to_channel_memory=AsyncMock()),
        _current_progress_by_channel={},
    )
    tool = ImageGeneratorTool(bot)
    message = SimpleNamespace(
        attachments=[], channel=SimpleNamespace(id=42, send=AsyncMock(
            return_value=SimpleNamespace(attachments=[SimpleNamespace(url=CDN)]),
        )),
    )
    response = response_for(profile, PNG)
    session = MagicMock()
    session.post.return_value = response
    session.get.return_value = response
    monkeypatch.setattr(bot_tools, "_get_shared_session", AsyncMock(return_value=session))
    monkeypatch.setattr(error_reporting, "_secrets", ())
    monkeypatch.setattr(error_reporting, "_store", None)
    error_reporting.configure_incident_store(tmp_path / "incidents.json")
    caplog.set_level(logging.INFO, logger="bot_tools")
    return SimpleNamespace(
        bot=bot, tool=tool, message=message, profile=profile, root=root,
        session=session, response=response,
    )


def generate(case, prompt=PROMPT, auto_send=False):
    image = "data:image/png;base64," + base64.b64encode(PNG).decode() if case.profile == "edit" else None
    return asyncio.run(case.tool.execute(case.message, prompt=prompt, image=image, auto_send=auto_send))


def test_cleanup_failure_is_private_and_does_not_abort_delivery(image_case, monkeypatch, caplog):
    case = image_case
    with monkeypatch.context() as patch:
        patch.setattr(bot_tools.os, "replace", MagicMock(side_effect=OSError(PROMPT)))
        patch.setattr(Path, "unlink", MagicMock(side_effect=PermissionError(PROMPT)))
        result = generate(case, auto_send=True)
    image = next(case.root.glob("_images/*.png"))
    assert image.read_bytes() == PNG and not image.with_suffix(".txt").exists()
    assert result.startswith("__IMAGE_SENT__ ") and f"Local path: {image} " in result
    assert "Image prompt sidecar" not in result and "https://redroom.zombiedawn.net" not in result
    case.message.channel.send.assert_awaited_once()
    assert case.message.channel.send.await_args.kwargs["file"].fp.getvalue() == PNG
    assert case.session.get.call_count + case.session.post.call_count == 1
    warnings = [record.getMessage() for record in caplog.records if record.levelno >= logging.WARNING]
    assert warnings == ["Image prompt sidecar write failed (OSError)", "Image prompt sidecar cleanup failed (PermissionError)"]
    leftovers = list(image.parent.glob(".*.txt.tmp"))
    assert len(leftovers) == 1
    leftovers[0].unlink()
