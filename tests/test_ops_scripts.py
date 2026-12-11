"""rollback.sh with stub commands, and the health check that deploy.sh shares with it."""

import os
import subprocess
from pathlib import Path

import pytest

SCRIPTS = Path(__file__).resolve().parents[1] / "scripts"
STOP = "instance.py dame-curie stop"
UP = "instance.py dame-curie up"

# Logs each command. It fails for a command that holds $FAIL_ON, and answers the reads.
SUDO = """#!/bin/bash
printf '%s\\n' "$*" >> "$LOG"
if [[ -n "$FAIL_ON" && "$*" == *"$FAIL_ON"* ]]; then exit 1; fi
case "$*" in
  *"-printf"*) printf "$DATABASES" ;;
  *"-type l"*) printf "$LINKS" ;;
  *"stat -c"*) echo 1005 1006 777 ;;
  *"s/^APP_IMAGE=//p"*) echo dame-curie-app:old ;;
  *"image inspect"*) echo oldrevision ;;
  *" inspect dame-curie-bot-1"*) echo "$SEAT" ;;
esac
"""


@pytest.fixture
def rollback(tmp_path):
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    for name, body in {
        "sudo": SUDO,
        "id": "#!/bin/bash\necho 1005\n",
        "sleep": "#!/bin/bash\n",
    }.items():
        (bin_dir / name).write_text(body)
        (bin_dir / name).chmod(0o755)
    log = tmp_path / "log"

    def run(*, fail_on="", databases="", links="", seat="running 0 oldrevision now"):
        log.write_text("")
        result = subprocess.run(
            ["bash", str(SCRIPTS / "rollback.sh"), "/backup"],
            env={
                "PATH": f"{bin_dir}:{os.environ['PATH']}",
                "LOG": str(log),
                "FAIL_ON": fail_on,
                "DATABASES": databases,
                "LINKS": links,
                "SEAT": seat,
            },
            capture_output=True,
            text=True,
            check=False,
        )
        return result, log.read_text().splitlines()

    return run


def _index(log, text):
    return next(i for i, line in enumerate(log) if text in line)


@pytest.mark.parametrize(
    ("failure", "cause"),
    [
        ({"fail_on": "test -f /backup/deploy.env"}, "deploy.env is missing"),
        (
            {"fail_on": "image inspect"},
            "'dame-curie-app:old' of the backup is not present",
        ),
        (
            {"links": "/backup/bot_control.json\\n"},
            "does not follow links: /backup/bot_control.json",
        ),
        ({"fail_on": "stat -c"}, "cannot read the owner and mode"),
        ({"fail_on": "cp -a"}, "cannot copy the current files"),
        (
            {"databases": "dame-curie-rag.a.db\\ndame-curie-rag.b.db\\n"},
            "dame-curie-rag.a.db, dame-curie-rag.b.db",
        ),
    ],
)
def test_rollback_finds_a_known_problem_before_it_stops_the_bot(
    rollback, failure, cause
):
    result, log = rollback(**failure)
    assert result.returncode == 1
    assert cause in result.stderr
    assert not any(STOP in line for line in log)


@pytest.mark.parametrize(
    "fail_on",
    [
        "-exec cp",
        "install -T -o 1005 -g 1006 -m 777 /backup/bot.env",
        "rm -f",
        "mv -fT",
        UP,
    ],
)
def test_a_failure_after_the_stop_says_that_the_bot_is_stopped(rollback, fail_on):
    result, log = rollback(fail_on=fail_on, databases="dame-curie-rag.db\\n")
    assert result.returncode == 1
    assert any(STOP in line for line in log)
    assert "The bot is stopped" in result.stderr
    assert UP in result.stderr


def test_rollback_restores_the_database_after_the_stop(rollback):
    result, log = rollback(databases="dame-curie-rag.before.db\\n")
    assert result.returncode == 0, result.stderr
    journal = "/backup/dame-curie-rag.before.db-wal /srv"
    order = [STOP, "-exec cp -a -t", "before.db /srv", "rm -f", journal, "mv -fT", UP]
    positions = [_index(log, text) for text in order]
    assert positions == sorted(positions)
    # The shell of the operator cannot read the data folder, so the pattern goes to find as it is.
    assert "-name dame-curie-rag.db*" in log[positions[1]]


def test_rollback_never_writes_through_a_live_file(rollback):
    """The bot can make bot_control.json a link, and cp as root follows a link."""
    _, log = rollback()
    assert not any(line.startswith("-n cp /backup/") for line in log)
    live = [
        line for line in log if "install -T -o 1005 -g 1006 -m 777 /backup/" in line
    ]
    assert len(live) == 5


def test_rollback_without_a_database_leaves_the_live_database_alone(rollback):
    result, log = rollback()
    assert result.returncode == 0, result.stderr
    assert not any("dame-curie-rag.db" in line for line in log)


@pytest.mark.parametrize(
    ("seat", "cause"),
    [
        ("exited 0 oldrevision now", "the status is 'exited'"),
        ("running 2 oldrevision now", "the restart count is '2'"),
        ("running 0 otherrevision now", "the revision is 'otherrevision'"),
    ],
)
def test_an_unhealthy_seat_is_a_failure(rollback, seat, cause):
    result, _ = rollback(seat=seat)
    assert result.returncode == 1
    assert cause in result.stderr
    assert "does not run correctly" in result.stderr
    assert UP in result.stderr
