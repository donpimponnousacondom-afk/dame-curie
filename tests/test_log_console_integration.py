import io
import signal
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, call

import pytest

from scripts import instance, log_filter
from scripts.log_console import jsonl


@pytest.mark.parametrize("action", ["up", "start", "stop", "restart", "down", "backup", "restore"])
def test_format_option_is_rejected_before_any_identity_access(monkeypatch, capsys, action):
    account = Mock(side_effect=AssertionError("no identity lookup"))
    monkeypatch.setattr(instance, "service_account", account)
    monkeypatch.setattr(instance.sys, "argv", ["instance.py", "dame-curie-fixture", action, "--format", "jsonl"])
    with pytest.raises(SystemExit) as error:
        instance.main()
    assert error.value.code == 2
    assert "--format is only available for logs" in capsys.readouterr().err
    account.assert_not_called()


@pytest.mark.parametrize("interrupted", [False, True])
def test_jsonl_follower_uses_same_child_only_interrupt_cleanup(monkeypatch, interrupted):
    process = Mock(pid=12345, stdout=io.StringIO("bot-1 | synthetic\n"))
    process.__enter__ = Mock(return_value=process)
    process.__exit__ = Mock(return_value=False)
    process.wait.return_value = 0
    popen = Mock(return_value=process)
    killpg = Mock()
    stream = Mock(side_effect=KeyboardInterrupt if interrupted else None)
    monkeypatch.setattr(log_filter.subprocess, "Popen", popen)
    monkeypatch.setattr(log_filter.os, "killpg", killpg)
    monkeypatch.setattr(jsonl, "write_jsonl", stream)
    monkeypatch.setattr(log_filter, "coalesce_logs", Mock(side_effect=AssertionError("JSONL must not coalesce")))
    command, env = ["docker", "compose", "logs", "--follow"], {"DOCKER_HOST": "synthetic"}
    old_path = sys.path.copy()
    log_filter.follow_logs(command, env, output_format="jsonl")
    assert sys.path == old_path
    popen.assert_called_once_with(command, env=env, stdout=subprocess.PIPE,
                                  stderr=subprocess.STDOUT, text=True, encoding="utf-8",
                                  errors="surrogateescape", start_new_session=True)
    stream.assert_called_once_with(process.stdout, sys.stdout)
    assert killpg.call_args_list == [call(12345, signal.SIGTERM), call(12345, signal.SIGKILL)]
    assert process.wait.call_args_list[-2:] == [call(timeout=5), call()]


@pytest.mark.parametrize("no_color", [None, "", "private-value-must-not-be-forwarded"])
@pytest.mark.parametrize("for_logs", [False, True], ids=["recovery", "logs"])
def test_root_reexec_preserves_only_logs_terminal_settings_and_no_bytecode(monkeypatch, no_color, for_logs):
    account = SimpleNamespace(pw_uid=1003, pw_name="dame-curie-fixture", pw_dir="/synthetic/home")
    environment = {"TERM": "screen-256color", "PYTHONPATH": "/synthetic/forbidden-imports", "API_KEY": "synthetic-secret"}
    if no_color is not None:
        environment["NO_COLOR"] = no_color
    monkeypatch.setattr(instance.os, "environ", environment)
    monkeypatch.setattr(instance.os, "geteuid", Mock(return_value=0))
    monkeypatch.setattr(instance.pwd, "getpwnam", Mock(return_value=account))
    arguments = ["instance.py", "--format", "auto", "dame-curie-fixture", "logs"] if for_logs else ["instance.py", "dame-curie-fixture", "backup", "/synthetic/archive.tar"]
    monkeypatch.setattr(instance.sys, "argv", arguments)
    execute = Mock(side_effect=SystemExit(0))
    monkeypatch.setattr(instance.os, "execv", execute)
    with pytest.raises(SystemExit):
        instance.service_account("dame-curie-fixture", for_logs=for_logs)
    path, argv = execute.call_args.args
    assert path == "/usr/sbin/runuser"
    expected = ["runuser", "-u", "dame-curie-fixture", "--", "/usr/bin/env", "-i",
                "HOME=/synthetic/home", "PATH=/usr/local/bin:/usr/bin:/bin", "XDG_RUNTIME_DIR=/run/user/1003"]
    if for_logs:
        expected.append("TERM=screen-256color")
        if no_color is not None:
            expected.append("NO_COLOR=1")
    expected.extend([sys.executable, *(("-B",) if for_logs else ()), str(Path(instance.__file__).resolve()), *arguments[1:]])
    assert argv == expected
    assert all("synthetic-secret" not in item and "forbidden-imports" not in item for item in argv)
    assert "private-value-must-not-be-forwarded" not in argv


@pytest.mark.parametrize("arguments,format", [
    (["dame-curie-fixture", "logs"], "auto"), (["--format", "console", "dame-curie-fixture", "logs"], "console"),
    (["dame-curie-fixture", "logs", "--format", "plain"], "plain"),
])
def test_logs_main_passes_parsed_terminal_intent_even_with_options_before_action(monkeypatch, arguments, format):
    account, app = object(), object()
    account_lookup, lifecycle = Mock(return_value=account), Mock()
    monkeypatch.setattr(instance.sys, "argv", ["instance.py", *arguments])
    monkeypatch.setattr(instance.sys, "dont_write_bytecode", False)
    monkeypatch.setattr(instance, "service_account", account_lookup)
    monkeypatch.setattr(instance, "Instance", Mock(return_value=app))
    monkeypatch.setattr(instance, "lifecycle", lifecycle)
    instance.main()
    account_lookup.assert_called_once_with("dame-curie-fixture", for_logs=True)
    lifecycle.assert_called_once_with(app, "logs", log_format=format, no_keys=False)
    assert sys.dont_write_bytecode
