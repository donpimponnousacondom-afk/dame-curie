"""Verify operator-approved image choices in both catalogs and on the HTTP wire."""

import asyncio
import base64
import json
import logging
from copy import deepcopy
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest
from aiohttp import web
from aiohttp.test_utils import TestServer

from bot import DameCurieBot
from bot_tools import close_shared_session
from config import parse_ai_settings
from provider_reload import apply_provider_reload, provider_round
from test_autonomy_engine import _engine
from test_image_features import GIF, OVERLAY_URI, PNG, SVG
from test_warm_ai_settings import IMAGES, _edit
from test_warm_ai_settings import image_http as image_http
from test_warm_ai_settings import queen as queen
from tool_schemas import TOOL_PARAMETERS, build_openai_tools

DETAIL = "gateway/gpt-image-2.6-sunburst"
FAST = "gateway/gpt-image-2.6-flare"
MODELS = {
    DETAIL: "Fine detail, demanding layouts and precise edits.",
    FAST: "Fast drafts and quick variations.",
}
CHOICES = IMAGES | {
    "IMAGE_GEN_ALLOW_MODEL_SELECTION": "true",
    "IMAGE_GEN_MODEL": DETAIL,
    "IMAGE_GEN_MODELS": json.dumps(MODELS),
    "IMAGE_GEN_FEATURES": json.dumps({DETAIL: ["svg"], FAST: ["svg"]}),
    "IMAGE_GEN_SVG_MODEL": "synthetic-author",
}
ANIMATED = CHOICES | {
    "IMAGE_GEN_FEATURES": json.dumps({model: ["svg", "gif"] for model in MODELS}),
}
OUTPUTS = {"png": PNG, "svg": SVG, "gif": GIF}


def test_catalogs_show_choices_and_features_only_when_enabled(
    queen: DameCurieBot,
) -> None:
    """Keep each model's instructions with its ID in the text and native catalogs."""
    original = deepcopy(TOOL_PARAMETERS["image_generator"])
    mixed = CHOICES | {
        "IMAGE_GEN_FEATURES": json.dumps({FAST: ["svg"], DETAIL: ["markup"]})
    }
    _edit(queen, **mixed)
    assert apply_provider_reload(queen)
    queen.tools = {"image_generator": queen.tools["image_generator"]}
    queen.plugin_manager.get_available_tools.return_value = {}
    queen._control["native_tool_calls"] = False
    text = queen._tool_system_prompt()
    schema = build_openai_tools(queen.tools)[0]["function"]
    props = schema["parameters"]["properties"]
    assert props["model"]["enum"] == [DETAIL, FAST]
    assert "model" not in schema["parameters"]["required"]
    assert "quality" not in props and "svg" not in props
    assert props["output_format"]["enum"] == ["svg"]
    assert "markup" in props and "frame_count" not in props
    for catalog in (schema["description"], text):
        assert f"{FAST} (output_format=svg): {MODELS[FAST]}" in catalog
        assert f"{DETAIL} (markup): {MODELS[DETAIL]}" in catalog
        assert "synthetic-author" not in catalog
    _edit(queen, **(mixed | {"IMAGE_GEN_ALLOW_MODEL_SELECTION": "false"}))
    assert apply_provider_reload(queen)
    locked = build_openai_tools(queen.tools)[0]["function"]
    assert not {"output_format", "model"}.intersection(
        locked["parameters"]["properties"]
    )
    assert FAST not in queen._tool_system_prompt()
    assert TOOL_PARAMETERS["image_generator"] == original
    result = asyncio.run(
        queen.tools["image_generator"].execute(
            SimpleNamespace(), prompt="test", model=FAST
        )
    )
    assert result.startswith("Error:") and "model" in result


def test_autonomy_receives_both_image_choices(
    queen: DameCurieBot, tmp_path: Path
) -> None:
    """Inspect the actual planner prompt. It has no separate tool schema."""
    _edit(queen, **CHOICES)
    assert apply_provider_reload(queen)
    engine = _engine(
        tmp_path, tools={"image_generator": queen.tools["image_generator"]}
    )
    generate = AsyncMock(return_value='{"actions":[{"kind":"do_nothing"}]}')
    engine.bot.ai_provider = SimpleNamespace(generate_response=generate)
    engine.bot._acquire_ai_slot = AsyncMock()
    engine.bot._release_ai_slot = AsyncMock()
    asyncio.run(engine.plan("test"))
    prompt = generate.await_args.args[0][0]["content"]
    for model, guidance in MODELS.items():
        assert f"{model} (output_format=svg): {guidance}" in prompt
    assert "synthetic-author" not in prompt


@pytest.mark.parametrize("route", ["source_channel_id", "channel_id"])
def test_autonomy_resolves_the_room_before_image_execution(
    queen: DameCurieBot, image_http: MagicMock, tmp_path: Path, route: str
) -> None:
    """Use the room for delivery. Keep routing metadata out of the image request."""
    _edit(queen, **CHOICES)
    assert apply_provider_reload(queen)
    tool = queen.tools["image_generator"]
    engine = _engine(tmp_path, tools={"image_generator": tool})
    channel = SimpleNamespace(id=42, guild=None)
    engine.bot.get_channel = lambda cid: channel if cid == channel.id else None
    args = {route: "42", "model": FAST, "prompt": "draft", "output_format": "svg"}
    action = {"kind": "run_tool", "tool_name": "image_generator", "tool_args": args}
    result = {}
    response = image_http.post.return_value.__aenter__.return_value
    response.text.return_value = json.dumps(
        {"data": [{"b64_json": base64.b64encode(SVG).decode()}]}
    )
    asyncio.run(engine._exec_run_tool(action, result))
    assert result["result"] == "success", result
    assert tool._deliver_generated_image.await_args.args[0].channel is channel
    assert result["tool_args"][route] == "42"
    image_http.post.assert_called_once()
    payload = image_http.post.call_args.kwargs["json"]
    assert payload["model"] == FAST and route not in payload
    assert payload["svg"] == {"model": "synthetic-author"}


async def _send_image_request(
    queen: DameCurieBot,
    message: SimpleNamespace,
    model: str,
    edit: bool,
    extension: str,
) -> tuple[str, list[tuple[str, str, dict]]]:
    """Keep the loopback server and real HTTP session on the same event loop."""
    received: list[tuple[str, str, dict]] = []

    async def respond(request: web.Request) -> web.Response:
        """Capture the actual JSON and headers without contacting a paid service."""
        received.append(
            (request.path, request.headers["Authorization"], await request.json())
        )
        return web.json_response(
            {
                "model": model.split("/", 1)[1],
                "quality": "high",
                "data": [{"b64_json": base64.b64encode(OUTPUTS[extension]).decode()}],
            }
        )

    app = web.Application()
    app.router.add_post("/v1/images/{operation}", respond)
    async with TestServer(app) as server:
        _edit(queen, **(ANIMATED | {"IMAGE_GEN_BASE_URL": str(server.make_url("/v1"))}))
        assert apply_provider_reload(queen)
        options = {} if extension == "png" else {"output_format": extension}
        if extension == "gif" and edit:
            options.update(frame_count=12, frame_duration_ms=100)
        try:
            result = await queen.tools["image_generator"].execute(
                message,
                prompt="a lantern",
                model=model,
                image=OVERLAY_URI if edit else "",
                auto_send=edit,
                **options,
            )
        finally:
            await close_shared_session()
    return result, received


@pytest.mark.parametrize("model", [DETAIL, FAST])
@pytest.mark.parametrize("edit", [False, True])
@pytest.mark.parametrize("extension", OUTPUTS)
def test_native_images_on_the_wire(
    queen: DameCurieBot,
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
    model: str,
    edit: bool,
    extension: str,
) -> None:
    """Exercise both real HTTP paths, the saved file, its sidecar and single delivery."""
    caplog.set_level(logging.INFO, logger="bot_tools")
    raw = OUTPUTS[extension]
    reported = model.split("/", 1)[1]
    message = SimpleNamespace(
        attachments=[], channel=SimpleNamespace(id=42, send=AsyncMock())
    )
    message.channel.send.return_value = SimpleNamespace(attachments=[])
    queen.memory.add_to_channel_memory = AsyncMock()
    queen.config.DAME_CURIE_SITE_DIR = str(tmp_path)
    queen.config.DAME_CURIE_IMAGE_PUBLIC_BASE_URL = "https://images.example.test"
    queen._current_progress_by_channel = {}
    result, received = asyncio.run(
        _send_image_request(queen, message, model, edit, extension)
    )
    payload = {
        "model": model,
        "prompt": "a lantern",
        "quality": "high",
        **json.loads(IMAGES["IMAGE_GEN_EXTRA_BODY"]),
    }
    if extension == "svg":
        payload.update(output_format="svg", svg={"model": "synthetic-author"})
    elif extension == "gif":
        payload["output_format"] = "gif"
        if edit:
            payload.update(frame_count=12, frame_duration_ms=100)
    if edit:
        payload["images"] = [{"image_url": OVERLAY_URI}]
    operation = "edits" if edit else "generations"
    assert received == [
        (f"/v1/images/{operation}", "Bearer synthetic-image-rotation", payload)
    ]
    assert queen.config.IMAGE_GEN_MODEL == DETAIL
    assert not result.startswith("Error")
    (saved,) = (tmp_path / "_images").glob(f"*.{extension}")
    assert saved.read_bytes() == raw
    assert saved.with_suffix(".txt").read_text() == "a lantern"
    assert "https://images.example.test/" + saved.name in result
    if edit:
        message.channel.send.assert_awaited_once()
        upload = message.channel.send.await_args.kwargs["file"]
        assert upload.filename.endswith("." + extension) and upload.fp.getvalue() == raw
    else:
        message.channel.send.assert_not_awaited()
    assert f'"reported_model": "{reported}"' in caplog.text
    assert '"reported_quality": "high"' in caplog.text


@pytest.mark.parametrize(
    ("args", "reason"),
    [
        ({"model": "gpt-image-2.6-flare"}, "match"),
        ({"model": FAST.upper()}, "match"),
        ({"model": [FAST]}, "match"),
        ({"model": FAST, "quality": "low"}, "quality"),
        ({"model": FAST, "output_format": "gif"}, FAST),
        ({"model": DETAIL, "output_format": "svg"}, DETAIL),
        ({"model": FAST, "markup": OVERLAY_URI}, FAST),
        ({"model": FAST, "svg": {"model": "other"}}, "svg"),
        ({"model": DETAIL, "output_format": ["svg"]}, "output_format"),
    ],
)
def test_wrong_profile_never_fetches_references(
    queen: DameCurieBot,
    image_http: MagicMock,
    args: dict,
    reason: str,
) -> None:
    """Refuse invalid choices before a reference download or billable POST."""
    mixed = CHOICES | {
        "IMAGE_GEN_FEATURES": json.dumps({FAST: ["svg"], DETAIL: ["gif", "markup"]})
    }
    _edit(queen, **mixed)
    assert apply_provider_reload(queen)
    result = asyncio.run(
        queen.tools["image_generator"].execute(
            SimpleNamespace(),
            prompt="test",
            image="https://images.example.test/ref.png",
            **args,
        )
    )
    assert result.startswith("Error:") and reason in result
    image_http.get.assert_not_called()
    image_http.post.assert_not_called()


@pytest.mark.parametrize(
    ("key", "value"),
    [
        ("IMAGE_GEN_ALLOW_MODEL_SELECTION", "unknown"),
        ("IMAGE_GEN_SVG_MODEL", ""),
        ("IMAGE_GEN_SVG_MODEL", " padded "),
        ("IMAGE_GEN_EXTRA_BODY", json.dumps({"model": DETAIL})),
        ("IMAGE_GEN_EXTRA_BODY", '{"svg":{"model":"other"}}'),
    ],
)
def test_invalid_choice_settings_keep_previous_profile(
    queen: DameCurieBot,
    key: str,
    value: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Reject ambiguous settings on reload and disable an invalid startup profile."""
    monkeypatch.setattr("config.FEATURE_REASONS", {})
    bad = CHOICES | {key: value}
    startup = parse_ai_settings(bad, startup=True)
    assert not startup["ENABLE_IMAGE_GEN"] and key in startup["IMAGE_GEN_CONFIG_ERROR"]
    _edit(queen, **CHOICES)
    assert apply_provider_reload(queen)
    previous = queen.config
    _edit(queen, **(bad | {key: f"'{value}'"}))
    assert not apply_provider_reload(queen)
    assert queen.config is previous
    assert (
        queen._provider_reload.status == "rejected"
        and key in queen._provider_reload.error
    )


def test_author_changes_at_idle_and_omission_restores_default(
    queen: DameCurieBot,
    image_http: MagicMock,
) -> None:
    """Verify no choice sticks to later calls and no SVG argument is invented."""
    _edit(queen, **CHOICES)
    assert apply_provider_reload(queen)
    tool = queen.tools["image_generator"]
    message = SimpleNamespace(attachments=[])
    image_http.post.return_value.__aenter__.return_value.text.return_value = json.dumps(
        {"data": [{"b64_json": base64.b64encode(SVG).decode()}]}
    )
    updated = CHOICES | {"IMAGE_GEN_SVG_MODEL": "new-author"}

    async def requests() -> None:
        """Hold the old image profile until an active turn releases it."""
        async with provider_round(queen):
            _edit(queen, **updated)
            assert not apply_provider_reload(queen)
            assert (
                await tool.execute(
                    message, prompt="first", model=FAST, output_format="svg"
                )
                == "saved"
            )
        assert apply_provider_reload(queen)
        assert (
            await tool.execute(message, prompt="second", output_format="svg") == "saved"
        )
        del updated["IMAGE_GEN_SVG_MODEL"]
        _edit(queen, **updated)
        assert apply_provider_reload(queen)
        assert (
            await tool.execute(message, prompt="third", output_format="svg") == "saved"
        )

    asyncio.run(requests())
    first, second, third = (
        call.kwargs["json"] for call in image_http.post.call_args_list
    )
    assert first["model"] == FAST and first["svg"] == {"model": "synthetic-author"}
    assert second["model"] == DETAIL and second["svg"] == {"model": "new-author"}
    assert third["model"] == DETAIL and "svg" not in third


def test_svg_default_keeps_operator_fields_and_exposes_gateway_downgrade(
    queen: DameCurieBot,
    image_http: MagicMock,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """The log distinguishes the request from an unexpected proxy response."""
    caplog.set_level(logging.INFO, logger="bot_tools")
    extra = {"output_format": "svg", "n": 1}
    _edit(queen, **(CHOICES | {"IMAGE_GEN_EXTRA_BODY": json.dumps(extra)}))
    assert apply_provider_reload(queen)
    response = image_http.post.return_value.__aenter__.return_value
    response.text.return_value = json.dumps(
        {
            "model": "unexpected-route",
            "quality": "medium",
            "data": [{"b64_json": base64.b64encode(SVG).decode()}],
        }
    )
    result = asyncio.run(
        queen.tools["image_generator"].execute(
            SimpleNamespace(attachments=[]),
            prompt="icon",
            model=FAST,
            target_message_id="12",
            message_id="12",
        )
    )
    assert result == "saved"
    image_http.post.assert_called_once()
    assert image_http.post.call_args.kwargs["json"] == {
        "model": FAST,
        "prompt": "icon",
        "quality": "high",
        "svg": {"model": "synthetic-author"},
        **extra,
    }
    assert queen.config.IMAGE_GEN_EXTRA_BODY == extra
    (done,) = [
        json.loads(record.message.removeprefix("Image request done "))
        for record in caplog.records
        if record.message.startswith("Image request done ")
    ]
    assert (done["model"], done["quality"]) == (FAST, "high")
    assert (done["reported_model"], done["reported_quality"]) == (
        "unexpected-route",
        "medium",
    )


def test_decode_error_keeps_the_gateway_report(
    queen: DameCurieBot, image_http: MagicMock, caplog: pytest.LogCaptureFixture
) -> None:
    """Record a reported downgrade even when the image cannot be decoded."""
    caplog.set_level(logging.INFO, logger="bot_tools")
    _edit(queen, **CHOICES)
    assert apply_provider_reload(queen)
    response = image_http.post.return_value.__aenter__.return_value
    response.text.return_value = json.dumps(
        {
            "model": "unexpected-route",
            "quality": "low",
            "data": [{"b64_json": "!"}],
        }
    )
    tool = queen.tools["image_generator"]
    result = asyncio.run(tool.execute(SimpleNamespace(attachments=[]), prompt="icon"))
    assert result.startswith("Error:") and "b64_json" in result
    tool._deliver_generated_image.assert_not_awaited()
    image_http.post.assert_called_once()
    (done,) = [
        json.loads(record.message.removeprefix("Image request done "))
        for record in caplog.records
        if record.message.startswith("Image request done ")
    ]
    assert done["outcome"] == "decode_error"
    assert (done["model"], done["quality"]) == (DETAIL, "high")
    assert (done["reported_model"], done["reported_quality"]) == (
        "unexpected-route",
        "low",
    )
