"""Check the cost and lifetime of optional image guidance."""

import asyncio
import base64
import json
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

from autonomy import TOOL_OUTPUT_FEEDBACK_TOKENS
from bot import (
    DameCurieBot,
    ToolCircuitBreaker,
    _tool_results_need_followup,
    image_or_caption_delivered,
)
from context_tokens import schema_tokens, token_count
from provider_reload import apply_provider_reload
from test_autonomy_engine import _engine
from test_image_features import GIF, OVERLAY_URI, PNG
from test_image_model_choice import ANIMATED, CHOICES, DETAIL, FAST, MODELS
from test_tts_silent import _native_bot, _native_call
from test_warm_ai_settings import _edit
from test_warm_ai_settings import image_http as image_http
from test_warm_ai_settings import queen as queen
from tool_schemas import build_openai_tools

# Measured with CHOICES and the local tokenizer before adding GIF to the catalog.
PREVIOUS_SVG_SCHEMA_TOKENS = 576
LOCKED = CHOICES | {
    "IMAGE_GEN_FEATURES": json.dumps({DETAIL: ["markup"], FAST: ["gif"]}),
    "IMAGE_GEN_ALLOW_MODEL_SELECTION": "false",
}


@pytest.fixture
def animation(queen: DameCurieBot, image_http: MagicMock) -> SimpleNamespace:
    """Run real dispatch with synthetic attachments and a local stand-in for the image endpoint."""
    _edit(queen, **ANIMATED)
    assert apply_provider_reload(queen)
    tool = queen.tools["image_generator"]
    tool._load_one = AsyncMock(return_value=(PNG, ""))
    channel = SimpleNamespace(id=42, send=AsyncMock(), guild=None)
    attachment = SimpleNamespace(
        url="https://example.test/fox.png", content_type="image/png"
    )
    return SimpleNamespace(
        bot=_native_bot({"image_generator": tool}, store_memory=True),
        tool=tool,
        message=SimpleNamespace(channel=channel, guild=None, attachments=[attachment]),
        http=image_http,
    )


def test_guide_follows_the_live_choices(
    queen: DameCurieBot, image_http: MagicMock
) -> None:
    """Do not teach a hidden model or a disabled option, even after a warm reload."""
    for settings in (ANIMATED, LOCKED, CHOICES):
        _edit(queen, **settings)
        assert apply_provider_reload(queen)
        tool = queen.tools["image_generator"]
        catalog = build_openai_tools({"image_generator": tool})
        function = catalog[0]["function"]
        params = function["parameters"]
        assert params["required"] == ["explanation", "prompt"]
        assert (
            'prompt=""' in function["description"] and "help" in function["description"]
        )
        assert "frame_count=12" not in str(catalog)
        guide = asyncio.run(tool.execute(SimpleNamespace(), prompt=""))
        assert not guide.startswith("Error")
        assert "No image" in guide and "send_file" in guide
        assert (
            "synthetic-author" not in guide and "synthetic-image-rotation" not in guide
        )
        assert "images.example.test" not in guide
        assert token_count(guide) <= TOOL_OUTPUT_FEEDBACK_TOKENS
        if settings is ANIMATED:
            assert schema_tokens(catalog) < PREVIOUS_SVG_SCHEMA_TOKENS
            assert params["properties"]["output_format"]["enum"] == ["gif", "svg"]
            assert "still" in params["properties"]["output_format"]["description"]
            assert "frame_count=12" in guide and "frame_duration_ms=100" in guide
            assert "1.2" in guide and "2000" in guide
            assert 'output_format="svg"' in guide and 'output_format="gif"' in guide
            for model, guidance in MODELS.items():
                assert model in guide and guidance in guide
        elif settings is CHOICES:
            assert "frame_count" not in guide and "gif" not in guide.lower()
            assert "svg" in guide and "markup" not in guide
        else:
            assert (
                FAST not in guide and "gif" not in guide.lower() and "svg" not in guide
            )
            assert "markup" in guide and "PNG" in guide
        assert build_openai_tools({"image_generator": tool}) == catalog
    image_http.post.assert_not_called()


def test_only_the_followup_receives_the_guide(animation: SimpleNamespace) -> None:
    """Keep the live result, the short audit record and the paid operation distinct."""
    bot = animation.bot
    bot._tool_breaker = ToolCircuitBreaker(failure_threshold=2)
    bot._tool_breaker.record_failure("image_generator")
    call = _native_call(
        "image_generator", {"prompt": "", "explanation": "Check timing."}
    )
    _, lines, images = asyncio.run(
        DameCurieBot._dispatch_tool_calls(
            bot, animation.message, "", native_tool_calls=[call], include_images=True
        )
    )
    assert not images and not image_or_caption_delivered(lines[0])
    assert _tool_results_need_followup(lines)
    assert "frame_duration_ms" in lines[0]
    assert bot._last_native_followup_messages[-1]["content"] == lines[0]
    assert bot.traces[0]["thoughts"] == "Check timing."
    ((_, row),) = bot.memory.added
    assert "No image" in row["tool_result"]
    assert "frame_duration_ms" not in str(row)
    bot._tool_breaker.record_failure("image_generator")
    assert bot._tool_breaker.is_open("image_generator")
    animation.tool._load_one.assert_not_awaited()
    animation.http.post.assert_not_called()
    animation.tool._deliver_generated_image.assert_not_awaited()
    animation.message.channel.send.assert_not_awaited()


@pytest.mark.parametrize("use_still", [True, False])
def test_guide_then_a_single_gif(animation: SimpleNamespace, use_still: bool) -> None:
    """Keep the original attachment available for an edit. An explicit empty image starts fresh."""
    bot, message = animation.bot, animation.message
    response = animation.http.post.return_value.__aenter__.return_value
    response.text.return_value = json.dumps(
        {"data": [{"b64_json": base64.b64encode(GIF).decode()}]}
    )
    options = {
        "prompt": "The fox blinks and returns to its starting pose.",
        "output_format": "gif",
        "frame_count": 12,
        "frame_duration_ms": 103,
    }
    if not use_still:
        options["image"] = ""
    for args in ({"prompt": ""}, options):
        call = _native_call(
            "image_generator", {"explanation": "Animate a fox.", **args}
        )
        _, lines = asyncio.run(
            DameCurieBot._dispatch_tool_calls(
                bot, message, "", native_tool_calls=[call]
            )
        )
        assert not lines[0].startswith("Tool image_generator: Error")
    animation.http.post.assert_called_once()
    request = animation.http.post.call_args
    payload = request.kwargs["json"]
    assert payload["frame_duration_ms"] == 103 and payload["frame_count"] == 12
    assert payload["model"] == DETAIL and "explanation" not in payload
    if use_still:
        animation.tool._load_one.assert_awaited_once_with(message.attachments[0].url)
        assert request.args[0].endswith("/images/edits")
        assert payload["images"] == [{"image_url": OVERLAY_URI}]
    else:
        animation.tool._load_one.assert_not_awaited()
        assert request.args[0].endswith("/images/generations")
        assert "images" not in payload
    animation.tool._deliver_generated_image.assert_awaited_once()
    assert bot.memory.added[-1][1]["tool_result"] == "Tool image_generator: saved"


def test_guide_keeps_configuration_errors_visible(animation: SimpleNamespace) -> None:
    """Do not record an unavailable tool as a successful help call."""
    animation.tool.bot.config.IMAGE_GEN_CONFIG_ERROR = "invalid image settings"
    call = _native_call(
        "image_generator", {"explanation": "Check options.", "prompt": ""}
    )
    _, lines = asyncio.run(
        DameCurieBot._dispatch_tool_calls(
            animation.bot, animation.message, "", native_tool_calls=[call]
        )
    )
    assert (
        lines[0].startswith("Tool image_generator: Error")
        and "invalid image settings" in lines[0]
    )
    assert animation.bot.memory.added[0][1]["tool_result"] == lines[0]
    animation.http.post.assert_not_called()


@pytest.mark.parametrize(
    "args",
    [
        {},
        {"prompt": None},
        {"prompt": "  "},
        {"prompt": "", "image": ""},
        {"prompt": "", "output_format": "gif"},
        {"prompt": "", "auto_send": True},
        {"prompt": "", "frame_count": 0},
        {"prompt": "", "model": FAST},
        {"prompt": "", "typo": 1},
    ],
)
def test_incomplete_image_calls_still_fail(
    animation: SimpleNamespace, args: dict
) -> None:
    """Only the deliberate empty prompt requests a guide."""
    result = asyncio.run(animation.tool.execute(animation.message, **args))
    assert result.startswith("Error:"), result
    animation.tool._load_one.assert_not_awaited()
    animation.http.post.assert_not_called()
    animation.tool._deliver_generated_image.assert_not_awaited()


def test_planner_keeps_the_guide_in_the_current_tick(
    animation: SimpleNamespace, tmp_path: Path
) -> None:
    """Return all help in planner feedback but keep it out of the action log."""
    engine = _engine(tmp_path, tools={"image_generator": animation.tool})
    channel = animation.message.channel
    engine.bot.get_channel = lambda cid: channel if cid == channel.id else None
    args = {"source_channel_id": "42", "prompt": ""}
    action = {"kind": "run_tool", "tool_name": "image_generator", "tool_args": args}
    result = {"kind": "run_tool"}
    asyncio.run(engine._exec_run_tool(action, result))
    assert result["result"] == "success", result
    assert "frame_count=12" in engine._tool_loop_feedback([result])
    assert result["content_summary"] == result["tool_output"].splitlines()[0]
    animation.http.post.assert_not_called()
    animation.tool._deliver_generated_image.assert_not_awaited()
