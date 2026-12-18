import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
import bot as bot_module
from bot import DameCurieBot
from response_observability import harness_block
from prompt_storage import PromptStore


class RecordingChannel:
    def __init__(self):
        self.id = 23
        self.sent = []

    async def send(self, content, **kwargs):
        assert len(content) <= 2000
        payload = {"content": content, **kwargs}
        attachment = kwargs.get("file")
        if attachment is not None:
            payload["file_bytes"] = attachment.fp.read()
            payload["filename"] = attachment.filename
        self.sent.append(payload)


@pytest.fixture
def longprompt_case():
    memory = SimpleNamespace(
        get_server_prompt=Mock(return_value=None),
        set_server_prompt=Mock(),
        clear_server_prompt=Mock(),
    )
    bot = SimpleNamespace(
        command_prefix="?",
        _control={"disabled_commands": []},
        _is_admin=lambda user_id: user_id == 7,
        memory=memory,
    )
    channel = RecordingChannel()
    message = SimpleNamespace(
        content="?longprompt",
        author=SimpleNamespace(id=7),
        channel=channel,
        guild=SimpleNamespace(id=31, name="Synthetic Guild"),
        attachments=[],
    )
    return bot, message, memory


@pytest.fixture
def disk_prompt_memory(tmp_path):
    store = PromptStore(tmp_path)
    memory = SimpleNamespace(
        get_server_prompt=lambda server_id: store.read_servers(retain_valid=True).get(str(server_id)),
        set_server_prompt=store.set_server,
        clear_server_prompt=store.delete_server,
    )
    return store, memory


@pytest.mark.parametrize(
    ("declared_size", "payload", "accepted"),
    [
        (bot_module.SERVER_PROMPT_MAX_BYTES, b"x" * bot_module.SERVER_PROMPT_MAX_BYTES, True),
        (bot_module.SERVER_PROMPT_MAX_BYTES + 1, b"x", False),
        (
            1,
            ("é" * (bot_module.SERVER_PROMPT_MAX_BYTES // 2 + 1)).encode("utf-8"),
            False,
        ),
    ],
)
def test_longprompt_upload_enforces_declared_and_actual_byte_limits(
    longprompt_case, declared_size, payload, accepted
):
    bot, message, memory = longprompt_case
    attachment = SimpleNamespace(
        filename="prompt.txt", size=declared_size, read=AsyncMock(return_value=payload)
    )
    message.attachments = [attachment]

    asyncio.run(DameCurieBot._handle_command(bot, message))

    if accepted:
        memory.set_server_prompt.assert_called_once_with("31", payload.decode("utf-8"))
        attachment.read.assert_awaited_once()
        assert len(message.channel.sent[0]["content"]) <= 120
        assert "x" * 100 not in message.channel.sent[0]["content"]
    else:
        memory.set_server_prompt.assert_not_called()
        response = message.channel.sent[0]["content"].lower()
        assert any(term in response for term in ("size", "limit", "large", "16 kib"))
        if declared_size > bot_module.SERVER_PROMPT_MAX_BYTES:
            attachment.read.assert_not_awaited()
        else:
            attachment.read.assert_awaited_once()


@pytest.mark.parametrize(
    ("payload", "reason"),
    [(b"", "empty"), (b"\xff", "utf-8")],
)
def test_longprompt_rejects_empty_or_malformed_utf8_without_mutating(
    longprompt_case, payload, reason
):
    bot, message, memory = longprompt_case
    previous = "existing prompt remains"
    memory.get_server_prompt.return_value = previous
    attachment = SimpleNamespace(
        filename="prompt.txt", size=len(payload), read=AsyncMock(return_value=payload)
    )
    message.attachments = [attachment]

    asyncio.run(DameCurieBot._handle_command(bot, message))

    memory.set_server_prompt.assert_not_called()
    assert memory.get_server_prompt.return_value == previous
    attachment.read.assert_awaited_once()
    response = message.channel.sent[0]["content"].lower()
    assert reason in response or (reason == "utf-8" and "decode" in response)
    assert previous not in response


@pytest.mark.parametrize(
    ("arguments", "filenames", "reason"),
    [
        ("", ["prompt.pdf"], ".txt"),
        ("inline text", ["prompt.txt"], "argument"),
        ("inline text", [], "argument"),
        ("", ["one.txt", "two.txt"], "one"),
    ],
)
def test_longprompt_rejects_wrong_extension_inline_args_and_multiple_files(
    longprompt_case, arguments, filenames, reason
):
    bot, message, memory = longprompt_case
    attachments = [
        SimpleNamespace(filename=filename, size=4, read=AsyncMock(return_value=b"text"))
        for filename in filenames
    ]
    message.content = "?longprompt" + (f" {arguments}" if arguments else "")
    message.attachments = attachments

    asyncio.run(DameCurieBot._handle_command(bot, message))

    memory.set_server_prompt.assert_not_called()
    memory.get_server_prompt.assert_not_called()
    for attachment in attachments:
        attachment.read.assert_not_awaited()
    response = message.channel.sent[0]["content"].lower()
    assert reason in response or (reason == "argument" and "inline" in response)


@pytest.mark.parametrize("command", ["prompt", "longprompt"])
@pytest.mark.parametrize(
    ("prompt", "exported"),
    [
        ("x" * bot_module.SERVER_PROMPT_MAX_BYTES, True),
        ("é" * (bot_module.SERVER_PROMPT_MAX_BYTES // 2 + 1), True),
        ("x" * bot_module.TEXT_ATTACHMENT_MAX_BYTES, True),
        ("é" * (bot_module.TEXT_ATTACHMENT_MAX_BYTES // 2 + 1), False),
    ],
    ids=["at-context-limit", "unicode-over-context-limit", "ascii-at-export-limit", "unicode-over-export-limit"],
)
def test_longprompt_export_enforces_utf8_byte_limit_without_truncation(
    longprompt_case, prompt, exported, command
):
    bot, message, memory = longprompt_case
    memory.get_server_prompt.return_value = prompt
    message.content = f"{bot.command_prefix}{command}"

    asyncio.run(DameCurieBot._handle_command(bot, message))

    memory.get_server_prompt.assert_called_once_with("31")
    memory.set_server_prompt.assert_not_called()
    assert ("omitted from model context" in message.channel.sent[0]["content"]) == (
        len(prompt.encode("utf-8")) > bot_module.SERVER_PROMPT_MAX_BYTES
    )
    if exported:
        assert message.channel.sent[0]["filename"] == "prompt.txt"
        assert message.channel.sent[0]["file_bytes"] == prompt.encode("utf-8")
        assert len(message.channel.sent[0]["content"]) <= 120
    else:
        assert len(message.channel.sent) == 1
        response = message.channel.sent[0]["content"].lower()
        assert any(term in response for term in ("size", "limit", "large", "512"))
        assert "file_bytes" not in message.channel.sent[0]
        assert len(response) <= 120


def test_longprompt_round_trips_exact_text_through_prompt_store(longprompt_case, disk_prompt_memory):
    bot, message, _ = longprompt_case
    store, memory = disk_prompt_memory
    bot.memory = memory
    prompt = "\ufeff \t1545541390392369165\r\n```🕊\r\n@everyone\r\n  "
    payload = prompt.encode("utf-8")
    message.attachments = [
        SimpleNamespace(
            filename="prompt.txt", size=len(payload), read=AsyncMock(return_value=payload)
        )
    ]

    asyncio.run(DameCurieBot._handle_command(bot, message))

    assert store.read_servers() == {"31": prompt}
    message.channel.sent.clear()
    message.attachments = []
    asyncio.run(DameCurieBot._handle_command(bot, message))
    assert message.channel.sent[0]["file_bytes"] == payload


@pytest.mark.parametrize("prefix", ["!", "?"])
def test_longprompt_without_stored_prompt_returns_a_short_upload_hint(
    longprompt_case, prefix
):
    bot, message, memory = longprompt_case
    bot.command_prefix = prefix
    message.content = f"{prefix}longprompt"

    asyncio.run(DameCurieBot._handle_command(bot, message))

    memory.get_server_prompt.assert_called_once_with("31")
    memory.set_server_prompt.assert_not_called()
    assert len(message.channel.sent) == 1
    hint = message.channel.sent[0]["content"].lower()
    assert len(hint) <= 2000
    assert "prompt" in hint
    assert any(term in hint for term in ("attach", "upload", ".txt"))
    assert f"{bot_module.SERVER_PROMPT_MAX_BYTES // 1024} kib" in hint
    assert "file" not in message.channel.sent[0]

    message.channel.sent.clear()
    message.content = f"{prefix}help"
    asyncio.run(DameCurieBot._handle_command(bot, message))
    help_text = "".join(item["content"] for item in message.channel.sent)
    upload_help = next(
        line
        for line in help_text.splitlines()
        if line.startswith(f"`{prefix}longprompt`")
    )
    assert f"{bot_module.SERVER_PROMPT_MAX_BYTES // 1024} KiB upload max" in upload_help
    assert f"{bot_module.TEXT_ATTACHMENT_MAX_BYTES // 1024} KiB" not in upload_help


def test_prompt_and_clearprompt_retain_their_existing_command_behavior(longprompt_case):
    bot, message, memory = longprompt_case
    prompt = "legacy inline @everyone\r\n```"
    message.content = "?prompt " + prompt

    asyncio.run(DameCurieBot._handle_command(bot, message))

    memory.set_server_prompt.assert_called_once_with("31", prompt)
    assert message.channel.sent[0]["content"] == harness_block("Prompt updated.")
    assert prompt not in message.channel.sent[0]["content"]
    allowed_mentions = message.channel.sent[0]["allowed_mentions"]
    assert not allowed_mentions.everyone
    assert not allowed_mentions.users
    assert not allowed_mentions.roles
    assert not allowed_mentions.replied_user

    message.channel.sent.clear()
    memory.get_server_prompt.return_value = prompt
    message.content = "?prompt"
    asyncio.run(DameCurieBot._handle_command(bot, message))
    # The stored prompt ends with a fence. The escape keeps it inside the one harness block.
    assert message.channel.sent[0]["content"] == harness_block(f"Current prompt for this server:\n{prompt}")
    assert message.channel.sent[0]["content"].count("```") == 2
    assert not message.channel.sent[0]["allowed_mentions"].everyone

    memory.set_server_prompt.reset_mock()
    message.channel.sent.clear()
    oversized = "x" * (bot_module.SERVER_PROMPT_MAX_BYTES + 1)
    message.content = "?prompt " + oversized
    asyncio.run(DameCurieBot._handle_command(bot, message))
    memory.set_server_prompt.assert_not_called()
    assert oversized not in message.channel.sent[0]["content"]
    assert "16 kib" in message.channel.sent[0]["content"].lower()

    message.channel.sent.clear()
    message.content = "?clearprompt"
    asyncio.run(DameCurieBot._handle_command(bot, message))
    memory.clear_server_prompt.assert_called_once_with("31")
    assert [item["content"] for item in message.channel.sent] == [harness_block("Server prompt cleared.")]
    assert not message.channel.sent[0]["allowed_mentions"].everyone
