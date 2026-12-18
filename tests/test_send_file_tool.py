import asyncio
from types import SimpleNamespace

from bot_tools import SendFileTool
from bot_tools import ShellTool
from bot_tools import ReasoningLogTool
from bot_tools import forget_shell_progress
from response_observability import harness_block


class FakePosted:
    def __init__(self, content):
        self.content = content
        self.deleted = False
        self.edits = []

    async def edit(self, content=None, **kwargs):
        self.content = content
        self.edits.append(content)

    async def delete(self):
        self.deleted = True


class FakeMessage:
    def __init__(self):
        self.files = []
        self.replies = []

        class FakeChannel:
            def __init__(self, outer):
                self.outer = outer
                self.id = 99
                self.sent = []

            async def send(self, content=None, file=None, **kwargs):
                if file is not None:
                    self.outer.files.append(file)
                posted = FakePosted(content)
                self.sent.append(posted)
                self.outer.replies.append(content)
                return posted

        self.channel = FakeChannel(self)

        class FakeAuthor:
            id = "1325265045600600135"

        self.author = FakeAuthor()

    async def send(self, content=None, file=None, **kwargs):
        return await self.channel.send(content=content, file=file, **kwargs)

    async def reply(self, content=None, file=None, **kwargs):
        return await self.channel.send(content=content, file=file, **kwargs)


def test_shell_tool_truncates_captured_output_to_max_output(monkeypatch):
    monkeypatch.setenv("DAME_CURIE_SHELL_MAX_OUTPUT", "100")
    class FakeBot:
        def _is_admin(self, user_id):
            return True

    tool = ShellTool(bot=FakeBot())
    message = FakeMessage()
    blob = ("line of shell output\n" * 80).encode()

    async def run():
        async def fake_run_shell(command, on_progress=None):
            return blob, b"", 0

        tool._run_shell_command = fake_run_shell
        result = await tool.execute(message, command="cat huge.log")
        assert "line of shell output" in result
        assert "... (truncated)" in result
        assert len(result) <= 150
        assert len(message.channel.sent) == 1
        posted = message.channel.sent[0]
        assert posted.content == harness_block("working on it…")

    asyncio.run(run())


def test_shell_progress_respects_shared_server_setting():
    class FakeBot:
        def _is_admin(self, user_id):
            return True

        def _progress_enabled(self, server_id):
            return False

    tool = ShellTool(bot=FakeBot())
    message = FakeMessage()
    message.guild = SimpleNamespace(id=99)

    async def run():
        async def fake_run_shell(command, on_progress=None):
            return b"quiet", b"", 0

        tool._run_shell_command = fake_run_shell
        result = await tool.execute(message, command="printf quiet")
        assert result == "quiet"
        assert message.channel.sent == []

    asyncio.run(run())


def test_same_turn_shell_calls_update_one_progress_message():
    class FakeBot:
        def _is_admin(self, user_id):
            return True

    tool = ShellTool(bot=FakeBot())
    message = FakeMessage()

    async def run():
        async def fake_run_shell(command, on_progress=None):
            return command.encode(), b"", 0

        tool._run_shell_command = fake_run_shell
        await tool.execute(message, command="date")
        await tool.execute(message, command="uname")
        assert len(message.channel.sent) == 1
        posted = message.channel.sent[0]
        assert "working on it…" in posted.content
        assert posted.edits
        assert not posted.deleted
        forget_shell_progress(tool.bot, message)
        assert not posted.deleted

    asyncio.run(run())


def test_reasoning_log_strips_nested_xml_from_thoughts():
    class FakeBot:
        def __init__(self):
            self.traces = []

        async def _record_llm_trace(self, message, payload):
            self.traces.append(payload)

    bot = FakeBot()
    tool = ReasoningLogTool(bot=bot)
    message = FakeMessage()

    async def run():
        result = await tool.execute(
            message,
            thoughts="<thoughts>User wants a site</thoughts><intent>create</intent><decision>build</decision> and some extra text",
        )
        assert result == "__REASONING_RECORDED__"

    asyncio.run(run())

    trace = bot.traces[0]
    assert "<thoughts>" not in trace["thoughts"]
    assert "<intent>" not in trace["thoughts"]
    assert "some extra text" in trace["thoughts"]
    assert trace["intent"] == "create"
    assert trace["decision"] == "build"


def test_reasoning_log_clamps_long_fields():
    class FakeBot:
        def __init__(self):
            self.traces = []

        async def _record_llm_trace(self, message, payload):
            self.traces.append(payload)

    bot = FakeBot()
    tool = ReasoningLogTool(bot=bot)
    message = FakeMessage()

    async def run():
        result = await tool.execute(
            message,
            thoughts="x" * 1000,
            intent="y" * 600,
        )
        assert result == "__REASONING_RECORDED__"

    asyncio.run(run())

    trace = bot.traces[0]
    assert len(trace["thoughts"]) <= 500
    assert len(trace["intent"]) <= 500


def test_shell_export_requires_registered_enabled_tool(tmp_path, monkeypatch):
    import bot_tools
    monkeypatch.setattr(bot_tools, "_shell_workspace", lambda: tmp_path)
    (tmp_path / "generated.txt").write_text("generated")
    for tools, enabled in [({}, True), ({"shell": ShellTool(bot=None)}, False)]:
        bot = SimpleNamespace(tools=tools, config=SimpleNamespace(ENABLE_SHELL=enabled))
        message = FakeMessage()
        tool = SendFileTool(bot=bot)
        for path in ["/home/dame-curie/generated.txt", str(tmp_path / "generated.txt")]:
            result = asyncio.run(tool.execute(message, path=path))
            assert "registered enabled" in result
        assert not message.files


def test_shell_export_generated_bound_file(tmp_path, monkeypatch):
    import bot_tools
    monkeypatch.setattr(bot_tools, "_shell_workspace", lambda: tmp_path)
    (tmp_path / "generated.txt").write_text("generated")
    bot = SimpleNamespace(tools={}, config=SimpleNamespace(ENABLE_SHELL=True))
    shell = ShellTool(bot=bot)
    bot.tools["shell"] = shell
    message = FakeMessage()
    result = asyncio.run(SendFileTool(bot=bot).execute(message, path="/home/dame-curie/generated.txt"))
    assert result == "__FILE_SENT__ Sent file: generated.txt (9 bytes)"
    assert message.files[0].fp.read() == b"generated"
    assert asyncio.run(shell._send_container_file(message, "/home/dame-curie/generated.txt")) == "generated.txt"
    assert message.files[1].fp.read() == b"generated"


def test_shell_export_rejects_traversal_symlink_and_arbitrary_copy(tmp_path, monkeypatch):
    import bot_tools
    workspace = tmp_path / "shell"
    workspace.mkdir()
    (tmp_path / "outside.txt").write_text("outside")
    (workspace / "escape.txt").symlink_to(tmp_path / "outside.txt")
    (workspace / "parent").symlink_to(tmp_path, target_is_directory=True)
    monkeypatch.setattr(bot_tools, "_shell_workspace", lambda: workspace)
    bot = SimpleNamespace(tools={}, config=SimpleNamespace(ENABLE_SHELL=True, DATA_DIR=str(tmp_path / "unused")))
    shell = ShellTool(bot=bot)
    bot.tools["shell"] = shell
    tool = SendFileTool(bot=bot)
    for path in ["/host/etc/shadow", "/etc/passwd", "/tmp/generated.txt", "/home/dame-curieish/outside.txt", "/home/dame-curie/../outside.txt", "/home/dame-curie//etc/passwd", "/home/dame-curie/escape.txt", "/home/dame-curie/parent/outside.txt"]:
        message = FakeMessage()
        assert asyncio.run(tool.execute(message, path=path)).startswith("Error")
        assert asyncio.run(shell._send_container_file(message, path)) is None
        assert not message.files


def test_shell_export_rejects_symlink_swapped_after_resolve(tmp_path, monkeypatch):
    import os
    import bot_tools
    workspace = tmp_path / "shell"
    workspace.mkdir()
    nested = workspace / "nested"
    nested.mkdir()
    (nested / "file.txt").write_text("safe")
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "file.txt").write_text("outside")
    monkeypatch.setattr(bot_tools, "_shell_workspace", lambda: workspace)
    bot = SimpleNamespace(tools={}, config=SimpleNamespace(ENABLE_SHELL=True))
    shell = ShellTool(bot=bot)
    bot.tools["shell"] = shell
    real_open = os.open

    def swap_open(path, flags, *args, **kwargs):
        if path == workspace and nested.is_dir() and not nested.is_symlink():
            nested.rename(workspace / "original")
            nested.symlink_to(outside, target_is_directory=True)
        return real_open(path, flags, *args, **kwargs)

    monkeypatch.setattr(os, "open", swap_open)
    message = FakeMessage()
    result = asyncio.run(SendFileTool(bot=bot).execute(message, path="/home/dame-curie/nested/file.txt"))
    assert result.startswith("Error")
    assert not message.files
