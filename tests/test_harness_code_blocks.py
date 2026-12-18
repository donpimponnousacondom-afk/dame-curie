"""Root, 18 December 2026: all text that is not her reply goes in a tagged code block.

PUBLIC_ERROR_TEXT is the only harness text without a block.
"""

import ast
import asyncio
from collections import Counter
from pathlib import Path
from types import SimpleNamespace

import discord

from bot import DameCurieBot
from error_reporting import PUBLIC_ERROR_TEXT
import jobs as jobs_module
from jobs import _post_thread
from response_observability import (
    FOOTER_MARKER,
    HARNESS_OPEN,
    harness_block,
    send_harness,
    strip_footer,
)

ROOT = Path(__file__).resolve().parents[1]


class Channel:
    def __init__(self):
        self.sent = []

    async def send(self, content=None, **kwargs):
        self.sent.append((content, kwargs))
        return SimpleNamespace(id=len(self.sent), content=content)


def test_harness_text_is_one_tagged_block_without_a_footer():
    bot = SimpleNamespace(
        _control={"footer_enabled": True}, _split_response=DameCurieBot._split_response
    )
    channel = Channel()
    none = discord.AllowedMentions.none()
    sent = asyncio.run(
        send_harness(bot, channel, "No reply: ```x``` @everyone", allowed_mentions=none)
    )
    assert channel.sent == [
        (
            f"{HARNESS_OPEN}No reply: `\u200b`\u200b`x`\u200b`\u200b` @everyone\n```",
            {"allowed_mentions": none},
        )
    ]
    assert sent.id == 1
    assert FOOTER_MARKER not in channel.sent[0][0]


def test_long_harness_text_is_split_and_only_the_first_chunk_gets_the_file():
    bot = SimpleNamespace(_control={}, _split_response=DameCurieBot._split_response)
    channel = Channel()
    none = discord.AllowedMentions.none()
    text = "\n".join(f"line {index} " + "x" * 80 for index in range(60))
    asyncio.run(
        send_harness(
            bot,
            channel,
            text,
            allowed_mentions=none,
            file="board.png",
            reference="origin",
        )
    )
    assert len(channel.sent) > 1
    assert channel.sent[0][1] == {
        "allowed_mentions": none,
        "file": "board.png",
        "reference": "origin",
    }
    assert all(kwargs == {"allowed_mentions": none} for _, kwargs in channel.sent[1:])
    for content, _ in channel.sent:
        assert content.startswith(HARNESS_OPEN) and content.endswith("\n```")
        assert content.count("```") == 2 and len(content) <= 2000
    bodies = [
        content.removeprefix(HARNESS_OPEN).removesuffix("\n```")
        for content, _ in channel.sent
    ]
    assert "\n".join(bodies) == text


def test_the_suffix_ends_each_chunk_and_after_ends_the_last_outside_the_block():
    bot = SimpleNamespace(_control={}, _split_response=DameCurieBot._split_response)
    channel = Channel()
    text = "\n".join(f"line {index} " + "x" * 80 for index in range(60))
    asyncio.run(send_harness(bot, channel, text, suffix="\nMARK", after="https://link"))
    contents = [content for content, _ in channel.sent]
    assert len(contents) > 1
    assert all(content.startswith(HARNESS_OPEN) for content in contents)
    assert all(content.endswith("\n```\nMARK") for content in contents[:-1])
    assert contents[-1].endswith("\n```\nMARK\nhttps://link")
    assert all(len(content) <= 2000 for content in contents)


def test_harness_block_stays_inside_its_limit():
    block = harness_block("``" * 2000, 1990)
    assert len(block) == 1990
    assert block.startswith(HARNESS_OPEN) and block.endswith("\n```")
    assert block.count("```") == 2


def test_footers_are_stripped_from_tagged_and_older_untagged_blocks():
    for opening in (HARNESS_OPEN, "```\n"):
        text = f"{opening}Footer: on\n- -{FOOTER_MARKER}\n```"
        assert strip_footer(text, self_authored=True) == f"{opening}Footer: on\n```"


class Thread:
    def __init__(self):
        self.sent = []

    async def send(self, content):
        self.sent.append(content)


def test_job_posts_fence_harness_text_but_not_the_public_error():
    thread = Thread()
    assert asyncio.run(_post_thread(thread, "Job abc cancelled."))
    assert asyncio.run(_post_thread(thread, PUBLIC_ERROR_TEXT))
    assert thread.sent == [harness_block("Job abc cancelled."), PUBLIC_ERROR_TEXT]


def test_job_posts_keep_the_mention_before_and_her_reply_after_the_block():
    thread = Thread()
    assert asyncio.run(_post_thread(thread, "Job abc running", mention="<@111>"))
    assert asyncio.run(_post_thread(thread, "Finished.", reply="Her answer."))
    assert thread.sent == [
        f"<@111>\n{harness_block('Job abc running')}",
        f"{harness_block('Finished.')}\nHer answer.",
    ]


def test_a_failed_job_post_records_her_reply_in_the_incident(monkeypatch):
    captured = []
    monkeypatch.setattr(
        jobs_module, "capture_incident", lambda *args, **kwargs: captured.append(kwargs)
    )

    class Refusing:
        async def send(self, content):
            raise RuntimeError("refused")

    assert not asyncio.run(_post_thread(Refusing(), "Finished.", reply="Her answer."))
    assert "Her answer." in captured[0]["details"]


def test_long_job_posts_are_split_and_not_cut():
    thread = Thread()
    text = "s" * 4000
    assert asyncio.run(_post_thread(thread, text))
    assert len(thread.sent) == 3
    assert all(
        content.startswith(HARNESS_OPEN) and len(content) <= 2000
        for content in thread.sent
    )
    assert (
        "".join(
            content.removeprefix(HARNESS_OPEN).removesuffix("\n```")
            for content in thread.sent
        )
        == text
    )


# Each Discord send in the application. A new send must use send_harness or
# harness_block, or post her own text. Then add it here with the reason.
REVIEWED_SENDS = Counter(
    {
        # Her text: replies, tool posts, autonomy posts and files.
        ("autonomy.py", "AutonomyEngine._exec_post_channel"): 3,
        ("autonomy.py", "AutonomyEngine._exec_send_dm"): 1,
        ("autonomy.py", "SyntheticMessage.reply"): 2,
        ("bot.py", "DameCurieBot._post_progress_update"): 1,
        ("bot.py", "DameCurieBot._send_with_slowmode"): 6,
        ("bot_tools.py", "CreatePollTool.execute"): 1,
        ("bot_tools.py", "EditMessageTool.execute"): 1,
        ("bot_tools.py", "ImageGeneratorTool._deliver_generated_image"): 1,
        ("bot_tools.py", "SendFileTool._send_blob"): 2,
        ("bot_tools.py", "SendMediaTool.execute"): 1,
        ("bot_tools.py", "SendMemeTool.execute"): 1,
        ("bot_tools.py", "SendMessageTool.execute"): 4,
        ("bot_tools.py", "ShellTool._send_container_file"): 1,
        ("bot_tools.py", "TtsTool.execute.send_discord_voice_message"): 1,
        ("bot_tools.py", "_chess_post_board"): 1,
        ("response_observability.py", "send_measured"): 1,
        ("tool_progress.py", "ToolProgress._deliver_final"): 2,
        # Harness text in a block, made by harness_block or prepare_delivery(code_block=True).
        ("bot_tools.py", "GuideTool.execute"): 2,
        ("bot_tools.py", "ShellTool._flush_shell_progress_unlocked"): 3,
        ("jobs.py", "_post_thread"): 1,
        ("jobs.py", "run_background_job"): 1,
        ("operator_commands.py", "send_private_error_report"): 2,
        ("plugins/checkers/tools.py", "CheckersMoveTool.execute"): 1,
        ("plugins/checkers/tools.py", "CheckersResignTool.execute"): 1,
        ("plugins/checkers/tools.py", "CheckersStartTool.execute"): 1,
        ("plugins/checkers/tools.py", "CheckersStateTool.execute"): 1,
        ("response_observability.py", "send_command_response"): 1,
        ("response_observability.py", "send_harness"): 1,
        ("tool_progress.py", "ToolProgress._flush"): 1,
        ("tool_progress.py", "ToolProgress._post_reply"): 2,
        # The tears text, the only plain harness text that root allows.
        ("operator_commands.py", "send_public_error"): 1,
        # The smoke test input. Its bot mention must ping, so root decides its format.
        ("smoke_runtime.py", "SmokeRuntime._handle"): 1,
    }
)


def _is_send(node) -> bool:
    """A direct send, reply, content edit or HTTP send, or a getattr of one of them."""
    if not isinstance(node, ast.Call):
        return False
    func = node.func
    if isinstance(func, ast.Attribute):
        if func.attr in {"send", "reply", "send_message"}:
            return True
        return func.attr == "edit" and any(k.arg == "content" for k in node.keywords)
    return (
        isinstance(func, ast.Name)
        and func.id == "getattr"
        and len(node.args) >= 2
        and isinstance(node.args[1], ast.Constant)
        and node.args[1].value in {"send", "reply", "edit"}
    )


def _sends(path: Path) -> Counter:
    found = Counter()

    def visit(node, name):
        for child in ast.iter_child_nodes(node):
            inner = name
            if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                inner = f"{name}.{child.name}" if name else child.name
            if _is_send(child):
                found[(path.relative_to(ROOT).as_posix(), inner)] += 1
            visit(child, inner)

    visit(ast.parse(path.read_text(encoding="utf-8")), "")
    return found


def test_every_discord_send_is_reviewed_for_the_harness_block():
    paths = sorted([*ROOT.glob("*.py"), *ROOT.glob("plugins/**/*.py")])
    found = Counter()
    for path in paths:
        found += _sends(path)
    assert found == REVIEWED_SENDS
