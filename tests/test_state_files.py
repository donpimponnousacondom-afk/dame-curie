"""A state file that cannot be read is never replaced, and it stops nothing else."""

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

import bot as bot_module
from autonomy import AutonomyStore
from bot import OWNER_IDS, DameCurieBot
from inbox import InboxStore
from rag_memory import RAGMemoryManager
from utils import _load_json_safe

BAD = ["{broken", "[1]", "null", '"text"']


@pytest.mark.parametrize("content", BAD)
@pytest.mark.parametrize(
    ("make", "name", "write"),
    [
        (
            AutonomyStore,
            "autonomy_state.json",
            lambda s: s.patch_state({"last_error": None}),
        ),
        (
            AutonomyStore,
            "autonomy_log.json",
            lambda s: s.append_log_entry({"action_kind": "test"}),
        ),
        (AutonomyStore, "autonomy_goals.json", lambda s: s.add_goal("a goal")),
        (
            InboxStore,
            "inbox.json",
            lambda s: s.upsert({"id": "x", "summary": "a notice"}),
        ),
    ],
)
def test_a_bad_state_file_is_never_replaced(tmp_path, make, name, write, content):
    path = tmp_path / name
    path.write_text(content)
    with pytest.raises(RuntimeError, match=f"{name} is not usable"):
        asyncio.run(write(make(str(tmp_path))))
    assert path.read_text() == content


def test_a_missing_or_empty_state_file_gives_the_default(tmp_path):
    path = tmp_path / "state.json"
    assert _load_json_safe(path, dict) == {}
    path.write_text("\n")
    assert _load_json_safe(path, dict) == {}


def _list_bot(tmp_path):
    bot = SimpleNamespace(
        _json_path=lambda name: tmp_path / name,
        _auto_channels={"1"},
        _jailbreak_servers={"1"},
        _progress_servers={"1"},
        _progress_servers_off={"1"},
        _shell_whitelist={"1"},
        _admins={*OWNER_IDS, "1"},
    )
    bot._try_load_str_set = DameCurieBot._try_load_str_set.__get__(bot)
    return bot


LISTS = [
    ("_load_auto_channels", "auto_channels.json", "_auto_channels"),
    ("_load_jailbreak", "jailbreak_servers.json", "_jailbreak_servers"),
    ("_load_progress_servers", "progress_servers.json", "_progress_servers"),
    ("_load_progress_servers", "progress_servers_off.json", "_progress_servers_off"),
    ("_load_shell_whitelist", "shell_whitelist.json", "_shell_whitelist"),
    ("_load_admins", "admins.json", "_admins"),
]


@pytest.mark.parametrize("content", ["[broken", "null", '"text"'])
@pytest.mark.parametrize(("loader", "name", "attribute"), LISTS)
def test_a_bad_list_file_is_an_error_and_keeps_the_list(
    tmp_path, loader, name, attribute, content
):
    bot = _list_bot(tmp_path)
    before = set(getattr(bot, attribute))
    (tmp_path / name).write_text(content)
    with pytest.raises(RuntimeError, match=f"{name} is not usable"):
        getattr(DameCurieBot, loader)(bot)
    assert getattr(bot, attribute) == before


@pytest.mark.parametrize(("loader", "name", "attribute"), LISTS)
def test_a_good_list_file_replaces_the_list(tmp_path, loader, name, attribute):
    bot = _list_bot(tmp_path)
    (tmp_path / name).write_text("[2, 3]")
    getattr(DameCurieBot, loader)(bot)
    expected = {"2", "3"} | (set(OWNER_IDS) if attribute == "_admins" else set())
    assert getattr(bot, attribute) == expected


def test_one_bad_list_does_not_stop_the_other_reloads(monkeypatch):
    names = [
        "_load_admins",
        "_load_auto_channels",
        "_load_jailbreak",
        "_load_progress_servers",
        "_load_sites",
        "_load_blacklist",
    ]
    bot = SimpleNamespace(
        **{name: Mock(side_effect=RuntimeError("bad file")) for name in names},
        _load_control=Mock(),
        _load_rem_control=AsyncMock(),
    )
    monkeypatch.setattr(bot_module, "apply_provider_reload", Mock())
    monkeypatch.setattr(bot_module, "close_retired_providers", AsyncMock())
    monkeypatch.setattr(
        asyncio, "sleep", AsyncMock(side_effect=[None, asyncio.CancelledError])
    )
    with pytest.raises(asyncio.CancelledError):
        asyncio.run(DameCurieBot._control_reload_loop(bot))
    for name in names:
        getattr(bot, name).assert_called_once_with(quiet=True)
    bot._load_control.assert_called_once_with()
    bot_module.apply_provider_reload.assert_called_once_with(bot)


def test_a_new_channel_never_deletes_the_rows_of_another(tmp_path):
    manager = RAGMemoryManager(str(tmp_path))

    async def fill():
        for number in range(40):
            await manager.add_to_channel_memory(
                str(number),
                {
                    "message_id": f"m{number}",
                    "author": "A",
                    "author_id": "7",
                    "content": "ok",
                },
            )

    asyncio.run(fill())
    rows = manager._db.execute(
        "SELECT COUNT(DISTINCT channel_id) AS c FROM vectors"
    ).fetchone()
    manager._db.close()
    assert rows["c"] == 40
