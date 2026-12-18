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
from bot_tools import SendMessageTool
from error_reporting import PUBLIC_ERROR_TEXT
import jobs as jobs_module
from jobs import _post_thread
from response_observability import (
    FOOTER_MARKER,
    HARNESS_OPEN,
    harness_block,
    prepare_delivery,
    render_footer,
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


def test_command_mentions_follow_the_block_so_they_stay_clickable():
    bot = SimpleNamespace(
        _is_admin=lambda uid: True,
        _admins={"100000000000000001", "100000000000000002"},
        command_prefix="!",
        _control={},
    )
    channel = Channel()
    channel.id = 5
    message = SimpleNamespace(
        channel=channel, author=SimpleNamespace(id=1), guild=None, content="!admin"
    )
    asyncio.run(DameCurieBot._handle_command(bot, message))
    assert channel.sent[0][0] == (
        harness_block("Admins:") + "\n<@100000000000000001>, <@100000000000000002>"
    )


def test_a_footer_leaves_room_for_her_reopened_code_fence():
    template = "x" * 280
    bot = SimpleNamespace(
        _control={"footer_enabled": True, "footer_format": template},
        bot_name="Dame Curie",
    )
    footer = render_footer(template, None, "Dame Curie")
    # Without the reserve, the second chunk fills the old limit, then gets "```\n" and the footer.
    old_limit = 2000 - len(footer) - 1
    text = "```py\n" + "a" * 100 + "\n" + "b" * (old_limit - 4) + "\n```"
    _, wire = prepare_delivery(
        bot, text, None, DameCurieBot._split_response, unmeasured=True
    )
    assert len(wire) > 1
    assert all(len(chunk) <= 2000 for chunk in wire)


def test_a_reply_without_a_fence_keeps_the_full_footer_limit():
    template = "x" * 280
    bot = SimpleNamespace(
        _control={"footer_enabled": True, "footer_format": template},
        bot_name="Dame Curie",
    )
    footer = render_footer(template, None, "Dame Curie")
    mention = " <@1482143139828596916>"
    text = "a" * (2000 - len(footer) - 1 - len(mention)) + mention
    _, wire = prepare_delivery(
        bot, text, None, DameCurieBot._split_response, unmeasured=True
    )
    assert wire == [f"{text}\n{footer}"]


def test_a_closed_fence_does_not_move_the_cut_into_a_mention():
    template = "x" * 280
    bot = SimpleNamespace(
        _control={"footer_enabled": True, "footer_format": template},
        bot_name="Dame Curie",
    )
    footer = render_footer(template, None, "Dame Curie")
    mention = " <@1482143139828596916>"
    line = "a" * (2000 - len(footer) - 1 - len(mention)) + mention
    _, wire = prepare_delivery(
        bot,
        "```py\npass\n```\n" + line,
        None,
        DameCurieBot._split_response,
        unmeasured=True,
    )
    assert wire == ["```py\npass\n```", f"{line}\n{footer}"]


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
        # Calls of the plain wrappers with her reply, her text next to tool calls, or her voice reply.
        ("bot.py", "DameCurieBot._handle_message_inner"): 5,
        ("bot.py", "DameCurieBot._play_vc_response"): 3,
        ("bot.py", "DameCurieBot._handle_vc_utterance"): 1,
        ("bot_tools.py", "CreatePollTool.execute"): 1,
        ("bot_tools.py", "EditMessageTool.execute"): 1,
        ("bot_tools.py", "ForwardMessageTool.execute"): 1,
        ("bot_tools.py", "ImageGeneratorTool._deliver_generated_image"): 1,
        ("bot_tools.py", "PostUpdateTool.execute"): 1,  # Her own text before the other tools.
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
        ("response_observability.py", "send_command_response"): 1,
        ("response_observability.py", "send_harness"): 1,
        ("tool_progress.py", "ToolProgress._flush"): 1,
        ("tool_progress.py", "ToolProgress._post_reply"): 2,
        # edit(**kwargs) on a channel, a role or a server, not on a message.
        ("bot_tools.py", "EditChannelTool.execute"): 1,
        ("bot_tools.py", "ManageRoleTool.execute"): 1,
        ("bot_tools.py", "EditServerTool.execute"): 1,
        # The tears text, the only plain harness text that root allows.
        ("operator_commands.py", "send_public_error"): 1,
        # The smoke test input. Its bot mention must ping, so root decides its format.
        ("smoke_runtime.py", "SmokeRuntime._handle"): 1,
        # The smoke observer forwards each send unchanged to the original http.send_message.
        ("smoke_runtime.py", "SmokeRuntime._observe_sends.observed_send"): 1,
    }
)


# Wrappers that post plain text. A call of one of them is a plain send too.
PLAIN_WRAPPERS = {"send_measured", "_send_with_slowmode", "_post_progress_update"}
SEND_NAMES = {"send", "reply", "send_message", "forward"}


ALL_SEND_NAMES = SEND_NAMES | PLAIN_WRAPPERS | {"edit"}


def _is_send_lookup(node) -> bool:
    """A getattr of a send, or an attribute of a send that is not called."""
    if isinstance(node, ast.Attribute):
        return node.attr in ALL_SEND_NAMES
    return (
        isinstance(node, ast.Call)
        and getattr(node.func, "id", "") == "getattr"
        and len(node.args) >= 2
        and isinstance(node.args[1], ast.Constant)
        and node.args[1].value in ALL_SEND_NAMES
    )


def _branches(node) -> list:
    """The values that a conditional or an "or" expression can give."""
    if isinstance(node, ast.IfExp):
        return [*_branches(node.body), *_branches(node.orelse)]
    if isinstance(node, ast.BoolOp):
        return [branch for value in node.values for branch in _branches(value)]
    return [node]


def _aliases(function) -> set[str]:
    """Names that a function saves from a send lookup, for example send_fn = getattr(channel, "send")."""
    names = set()
    for node in ast.walk(function):
        if isinstance(node, (ast.Assign, ast.AnnAssign, ast.NamedExpr)):
            targets = node.targets if isinstance(node, ast.Assign) else [node.target]
            if node.value is not None and any(
                _is_send_lookup(branch) for branch in _branches(node.value)
            ):
                names |= {t.id for t in targets if isinstance(t, ast.Name)}
    return names


def _is_send(node, aliases=frozenset()) -> bool:
    """A direct send, reply, content edit, HTTP send, plain wrapper call, or a call through a send alias."""
    if not isinstance(node, ast.Call):
        return False
    func = node.func
    if isinstance(func, ast.Call) and _is_send_lookup(func):
        return True
    if isinstance(func, (ast.IfExp, ast.BoolOp)):
        return any(
            _is_send_lookup(branch) or getattr(branch, "id", "") in aliases
            for branch in _branches(func)
        )
    name = func.attr if isinstance(func, ast.Attribute) else getattr(func, "id", "")
    if isinstance(func, ast.Name) and name in aliases:
        return True
    if name in PLAIN_WRAPPERS or (
        isinstance(func, ast.Attribute) and name in SEND_NAMES
    ):
        return True
    # A keyword of None is **kwargs, which can hold content.
    return (
        isinstance(func, ast.Attribute)
        and name == "edit"
        and any(k.arg in {"content", None} for k in node.keywords)
    )


def _count_sends(tree, file: str) -> Counter:
    found = Counter()

    def visit(node, name, aliases):
        for child in ast.iter_child_nodes(node):
            inner, inner_aliases = name, aliases
            if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                inner = f"{name}.{child.name}" if name else child.name
            if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef)):
                inner_aliases = aliases | _aliases(child)
            if _is_send(child, inner_aliases):
                found[(file, inner)] += 1
            visit(child, inner, inner_aliases)

    visit(tree, "", frozenset())
    return found


def _sends(path: Path) -> Counter:
    return _count_sends(
        ast.parse(path.read_text(encoding="utf-8")), path.relative_to(ROOT).as_posix()
    )


def test_every_discord_send_is_reviewed_for_the_harness_block():
    paths = sorted([*ROOT.glob("*.py"), *ROOT.glob("plugins/**/*.py")])
    found = Counter()
    for path in paths:
        found += _sends(path)
    assert found == REVIEWED_SENDS


def test_the_scanner_finds_indirect_sends():
    for source in (
        'getattr(channel, "send")("x")',
        '(message.reply if reply else channel.send)("x")',
        "original.forward(destination)",
        "message.edit(**changes)",
        "send_measured(bot, channel, text, None)",
        "state.http.send_message(1, params=params)",
    ):
        assert _is_send(ast.parse(source).body[0].value), source
    assert not _is_send(ast.parse("role.edit(name='x')").body[0].value)


def test_the_scanner_counts_each_call_through_a_saved_send():
    source = """
async def post(bot, channel, message):
    send_fn = getattr(channel, "send", None)
    slow = getattr(bot, "_send_with_slowmode", None) if bot else None
    edit: object = message.edit
    if (reply := getattr(message, "reply", None) or None):
        await reply("five")
    if callable(getattr(message, "reply", None)):
        await send_fn("one")
        await send_fn("two")
        await slow(channel, "three")
        await edit(content="four")
        await (send_fn if bot else edit)("six")
"""
    assert _count_sends(ast.parse(source), "x.py") == Counter({("x.py", "post"): 6})


def test_after_that_does_not_fit_is_its_own_message():
    bot = SimpleNamespace(_control={}, _split_response=DameCurieBot._split_response)
    channel = Channel()
    after = " ".join(f"<@{10**18 + index}>" for index in range(80))
    asyncio.run(send_harness(bot, channel, "x" * 1500, after=after))
    assert [content for content, _ in channel.sent] == [
        harness_block("x" * 1500),
        after,
    ]


def test_a_splitter_without_fence_repair_keeps_the_full_limit():
    template = "x" * 20
    bot = SimpleNamespace(
        _control={"footer_enabled": True, "footer_format": template},
        bot_name="Dame Curie",
    )
    footer = render_footer(template, None, "Dame Curie")
    limit = 2000 - len(footer) - 1
    text = "```\n" + "y" * (limit - 4) + "\n" + "z" * 100 + "\n```"
    _, wire = prepare_delivery(
        bot,
        text,
        None,
        SendMessageTool._chunks,
        unmeasured=True,
        limit=2000,
        fence_repair=False,
    )
    assert wire == ["```\n" + "y" * (limit - 4), "z" * 100 + "\n```\n" + footer]


def test_a_fenced_reply_that_fits_stays_one_message():
    template = "x" * 280
    bot = SimpleNamespace(
        _control={"footer_enabled": True, "footer_format": template},
        bot_name="Dame Curie",
    )
    footer = render_footer(template, None, "Dame Curie")
    tail = "def run():\n    pass\n```"
    head = "```py\n"
    text = head + "#" * (2000 - len(footer) - 1 - len(head) - len(tail)) + tail
    _, wire = prepare_delivery(
        bot, text, None, DameCurieBot._split_response, unmeasured=True
    )
    assert wire == [f"{text}\n{footer}"]


def test_a_word_equal_to_a_sticker_name_stays_her_text():
    sticker = SimpleNamespace(name="Dame", format=SimpleNamespace(name="png"))
    guild = SimpleNamespace(stickers=[sticker])
    text = harness_block("note") + "\nDame Curie says hi"
    assert DameCurieBot._extract_stickers_from_text(None, text, guild) == (text, [])
    tagged = DameCurieBot._extract_stickers_from_text(
        None, "hi [STICKER (Dame)]", guild
    )
    assert tagged == ("hi", [sticker])
