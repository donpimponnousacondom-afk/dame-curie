import io
import signal
from unittest.mock import Mock

import pytest

from scripts import log_filter
from scripts.log_console import terminal
from scripts.log_console.terminal import capabilities


def test_noninteractive_exit_request_raises_once_then_allows_cleanup():
    request = log_filter.StopRequest()
    with pytest.raises(KeyboardInterrupt):
        request.interrupt(signal.SIGTERM, None)
    for number in (signal.SIGTERM, signal.SIGHUP, signal.SIGINT):
        request.interrupt(number, None)
    assert request.stopped


def test_capability_failure_and_dumb_terminal_do_not_paint(monkeypatch):
    class SyntheticTTY(io.StringIO):
        def isatty(self):
            return True

        def fileno(self):
            return 1

    assert capabilities(io.StringIO(), io.StringIO(), {"TERM": "screen-256color"}) is None
    input, output = SyntheticTTY(), SyntheticTTY()
    assert capabilities(input, output, {"TERM": "dumb"}) is None
    monkeypatch.setattr(terminal.curses, "setupterm", Mock(side_effect=terminal.curses.error("synthetic missing terminfo")))
    assert capabilities(input, output, {"TERM": "not-installed"}) is None
    monkeypatch.setattr(log_filter.sys, "stdin", input)
    monkeypatch.setattr(log_filter.sys, "stdout", output)
    monkeypatch.setenv("TERM", "dumb")
    stream, interactive = log_filter.select_stream("auto", lambda: False)
    assert stream is log_filter.coalesce_logs and not interactive
    assert output.getvalue() == ""
