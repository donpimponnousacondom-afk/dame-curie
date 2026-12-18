"""After a real exchange, the whole room stays on watch without another @."""

import asyncio
from types import SimpleNamespace

import pytest

from autonomy import (
    _format_memory_context_line,
    _message_relation_tags,
    _reply_relation_bit,
)
from bot import DameCurieBot
from concurrency_safety import KeyedLocks
from control_defaults import DEFAULT_CONTROL
from message_pipeline import ReplyQueue


def _bot(*, watch_seconds=180, debounce_seconds=0.05, watch_enabled=True):
    bot = SimpleNamespace(
        _control={
            "conversation_watch_enabled": watch_enabled,
            "conversation_watch_seconds": watch_seconds,
            "conversation_watch_debounce_seconds": debounce_seconds,
        },
        _conversation_watch={},
        _watch_states={},
        _watch_debounce={},
        _channel_locks=KeyedLocks(),
        _typing_users={},
        _blacklist=set(),
        _replying_channels=set(),
        _recent_users={},
        _active_requests={},
        _active_request_user={},
        _rem_running=False,
        user=SimpleNamespace(
            id=1382894657624866889, display_name="Curie", name="curie"
        ),
    )
    bot._conversation_watch_seconds = DameCurieBot._conversation_watch_seconds.__get__(
        bot
    )
    bot._conversation_watch_enabled = DameCurieBot._conversation_watch_enabled.__get__(
        bot
    )
    bot._watch_state = DameCurieBot._watch_state.__get__(bot)
    bot._watch_address_signal = DameCurieBot._watch_address_signal.__get__(bot)
    bot._note_watch_message = DameCurieBot._note_watch_message.__get__(bot)
    bot._note_watch_silence = DameCurieBot._note_watch_silence.__get__(bot)
    bot._arm_conversation_watch = DameCurieBot._arm_conversation_watch.__get__(bot)
    bot._conversation_watch_active = DameCurieBot._conversation_watch_active.__get__(bot)
    bot._conversation_watch_prompt = DameCurieBot._conversation_watch_prompt.__get__(bot)
    bot._watch_burst_prompt_lines = DameCurieBot._watch_burst_prompt_lines.__get__(bot)
    bot._message_addresses_self = DameCurieBot._message_addresses_self.__get__(bot)
    bot._directly_addressed = DameCurieBot._directly_addressed.__get__(bot)
    bot._content_without_self_mention = (
        DameCurieBot._content_without_self_mention.__get__(bot)
    )
    bot._is_bare_ping = DameCurieBot._is_bare_ping.__get__(bot)
    bot._soft_addressed = DameCurieBot._soft_addressed.__get__(bot)
    bot._reply_meta_from_message = DameCurieBot._reply_meta_from_message.__get__(bot)
    bot._replying_to_other = DameCurieBot._replying_to_other.__get__(bot)
    bot._addressing_someone_else = DameCurieBot._addressing_someone_else.__get__(bot)
    bot._watch_followup_is_directed = DameCurieBot._watch_followup_is_directed.__get__(
        bot
    )
    bot._watch_pressure_threshold = DameCurieBot._watch_pressure_threshold.__get__(bot)
    bot._watch_reply_pressure = DameCurieBot._watch_reply_pressure.__get__(bot)
    bot._channel_turn_active = DameCurieBot._channel_turn_active.__get__(bot)
    bot._busy_reason = DameCurieBot._busy_reason.__get__(bot)
    bot._should_live_reply = DameCurieBot._should_live_reply.__get__(bot)
    bot._arm_watch_from_own_message = DameCurieBot._arm_watch_from_own_message.__get__(
        bot
    )
    bot._watch_debounce_seconds = DameCurieBot._watch_debounce_seconds.__get__(bot)
    bot._cancel_watch_debounce = DameCurieBot._cancel_watch_debounce.__get__(bot)
    bot._queue_watch_reply = DameCurieBot._queue_watch_reply.__get__(bot)
    bot._touch_watch_debounce = DameCurieBot._touch_watch_debounce.__get__(bot)
    bot._flush_watch_reply = DameCurieBot._flush_watch_reply.__get__(bot)
    bot._maybe_live_reply = DameCurieBot._maybe_live_reply.__get__(bot)
    bot._get_channel_lock = DameCurieBot._get_channel_lock.__get__(bot)
    bot._channel_lock_timeout = DameCurieBot._channel_lock_timeout.__get__(bot)
    # Reply generation is serialized by the queue, not by the channel lock.
    # Bind through a late lookup so a test can still swap _handle_message.
    bot._reply_queue = ReplyQueue(max_directed=8, max_age=300.0)
    bot._reply_queue.bind(
        lambda message, content: bot._handle_message(message, content)
    )
    bot._dispatch_reply = DameCurieBot._dispatch_reply.__get__(bot)
    bot._should_interrupt_inflight = DameCurieBot._should_interrupt_inflight.__get__(bot)
    bot._track_task = lambda task: task
    bot._update_recent_users = DameCurieBot._update_recent_users.__get__(bot)
    bot._prune_typing = DameCurieBot._prune_typing.__get__(bot)
    bot._note_typing = DameCurieBot._note_typing.__get__(bot)
    bot._clear_typing = DameCurieBot._clear_typing.__get__(bot)
    bot._typing_in_channel = DameCurieBot._typing_in_channel.__get__(bot)
    bot._typing_channel_ids = DameCurieBot._typing_channel_ids.__get__(bot)
    bot._typing_prompt_lines = DameCurieBot._typing_prompt_lines.__get__(bot)
    bot._TYPING_TTL_SECONDS = DameCurieBot._TYPING_TTL_SECONDS
    return bot


def _plain_followup(
    *,
    content="wow fancy i am doing fine myself",
    author_id=1471821513824014480,
    display_name="Z3ki",
    reference=None,
):
    return SimpleNamespace(
        channel=SimpleNamespace(id=1506001126426808511),
        author=SimpleNamespace(id=author_id, bot=False, display_name=display_name),
        mentions=[],
        mention_everyone=False,
        role_mentions=[],
        content=content,
        guild=SimpleNamespace(me=None, get_member=lambda _uid: None),
        reference=reference,
    )


@pytest.fixture
def role_ping() -> tuple[SimpleNamespace, SimpleNamespace]:
    bot = _bot(watch_seconds=0, watch_enabled=False)
    message = _plain_followup(content="<@&700> everyone ready?")
    message.id = 101
    message.role_mentions = [SimpleNamespace(id=700)]
    member = SimpleNamespace(id=bot.user.id, roles=[SimpleNamespace(id=100), SimpleNamespace(id=700)])
    message.guild = SimpleNamespace(id=100, me=member, get_member=lambda uid: member if uid == bot.user.id else None)
    return bot, message


def test_assigned_role_ping_dispatches_with_conversation_watch_disabled(role_ping) -> None:
    bot, message = role_ping
    handled = []

    async def handle(message, content=None):
        handled.append(content)

    bot._handle_message = handle

    async def run():
        assert bot._should_live_reply(message)
        signal = bot._watch_address_signal(message)
        assert signal.direct and not signal.soft
        await bot._maybe_live_reply(message, message.content)
        await _drain(bot)
        assert handled == [message.content]

    asyncio.run(run())


def test_group_role_ping_does_not_interrupt_a_running_turn(role_ping) -> None:
    bot, message = role_ping
    cid = str(message.channel.id)
    bot._active_requests[cid] = SimpleNamespace(done=lambda: False)
    bot._active_request_user[cid] = str(message.author.id)

    async def run():
        assert bot._directly_addressed(message)
        assert not bot._should_interrupt_inflight(message)
        message.mentions = [bot.user]
        assert bot._should_interrupt_inflight(message)

    asyncio.run(run())


async def _drain(bot, spins=400):
    """Let the reply queue run to completion.

    Dispatch is no longer inline: ``_maybe_live_reply`` hands the message to
    the per-channel queue and returns, so a test has to yield for the pump.
    """
    queue = bot._reply_queue
    for _ in range(spins):
        await asyncio.sleep(0)
        pending = queue.any_active() or any(
            queue.depth(cid)
            for cid in list(queue._channels)  # noqa: SLF001
        )
        if not pending:
            return


def test_watch_default_is_three_minutes():
    assert DEFAULT_CONTROL["conversation_watch_enabled"] is True
    assert DEFAULT_CONTROL["conversation_watch_seconds"] == 180
    missing = SimpleNamespace(_control={})
    assert DameCurieBot._conversation_watch_enabled(missing) is True
    assert DameCurieBot._conversation_watch_seconds(missing) == 180.0
    garbage = SimpleNamespace(_control={"conversation_watch_seconds": "nope"})
    assert DameCurieBot._conversation_watch_seconds(garbage) == 180.0


def test_watch_disabled_when_toggle_off():
    bot = _bot(watch_enabled=False)

    async def run():
        DameCurieBot._arm_conversation_watch(bot, "ch")
        assert bot._conversation_watch == {}
        assert DameCurieBot._conversation_watch_active(bot, "ch") is False
        chatter = _plain_followup(content="anyway what are you up to later")
        bot._conversation_watch[str(chatter.channel.id)] = (
            asyncio.get_running_loop().time() + 999
        )
        assert DameCurieBot._conversation_watch_active(bot, chatter.channel.id) is False
        assert DameCurieBot._should_live_reply(bot, chatter) is False

    asyncio.run(run())


def test_being_ignored_raises_the_bar():
    """Same line, same room - but his last few turns there went unanswered."""
    bot = _bot()

    async def run():
        cid = 1506001126426808511
        DameCurieBot._arm_conversation_watch(bot, cid)
        ping = _plain_followup(content="hey")
        ping.mentions = [bot.user]
        DameCurieBot._note_watch_message(bot, ping)
        plain = _plain_followup(content="wow fancy i am doing fine myself")
        assert DameCurieBot._should_live_reply(bot, plain) is True
        bot._watch_states[str(cid)].silent_streak = 2
        assert DameCurieBot._should_live_reply(bot, plain) is False

    asyncio.run(run())


def test_watch_yields_while_he_is_busy():
    """Nothing unprompted while a turn is running - his or anyone's."""
    bot = _bot()

    async def run():
        cid = 1506001126426808511
        DameCurieBot._arm_conversation_watch(bot, cid)
        named = _plain_followup(content="curie say hi")
        assert DameCurieBot._should_live_reply(bot, named) is True
        # Mid image-gen in this very room.
        bot._replying_channels.add(str(cid))
        assert DameCurieBot._busy_reason(bot, cid) == "a turn is in flight in this room"
        assert DameCurieBot._should_live_reply(bot, named) is False
        # Busy in a different room is still busy: one turn, one Curie.
        bot._replying_channels = {"9999"}
        assert DameCurieBot._should_live_reply(bot, named) is False
        bot._replying_channels = set()
        assert DameCurieBot._should_live_reply(bot, named) is True
        # A hard ping goes through anything.
        bot._replying_channels = {str(cid)}
        ping = _plain_followup(content="hey")
        ping.mentions = [bot.user]
        assert DameCurieBot._should_live_reply(bot, ping) is True

    asyncio.run(run())


def test_busy_covers_rem():
    bot = _bot()

    async def run():
        cid = 1506001126426808511
        DameCurieBot._arm_conversation_watch(bot, cid)
        named = _plain_followup(content="curie say hi")
        bot._rem_running = True
        assert DameCurieBot._busy_reason(bot, cid) == "REM is running"
        assert DameCurieBot._should_live_reply(bot, named) is False
        bot._rem_running = False
        assert DameCurieBot._busy_reason(bot, cid) == ""
        assert DameCurieBot._should_live_reply(bot, named) is True

    asyncio.run(run())


def test_watch_expires():
    bot = _bot()

    async def run():
        DameCurieBot._arm_conversation_watch(bot, "ch")
        assert DameCurieBot._conversation_watch_active(bot, "ch") is True
        bot._conversation_watch["ch"] = asyncio.get_running_loop().time() - 1
        assert DameCurieBot._conversation_watch_active(bot, "ch") is False

    asyncio.run(run())


def test_watch_line_is_his_choice():
    bot = _bot()
    named = _plain_followup(content="EZE curie")
    assert DameCurieBot._should_live_reply(bot, named) is False

    async def run():
        DameCurieBot._arm_conversation_watch(bot, named.channel.id)
        # Past the bar he still gets the turn and the last word on speaking.
        assert DameCurieBot._should_live_reply(bot, named) is True
        assert DameCurieBot._watch_followup_is_directed(bot, named) is True
        ambient = _plain_followup(content="EZE")
        assert DameCurieBot._watch_followup_is_directed(bot, ambient) is False

    asyncio.run(run())


def test_talking_about_him_is_still_his_choice():
    bot = _bot()
    msg = _plain_followup(content="that's why they don't have access to curie")

    async def run():
        DameCurieBot._arm_conversation_watch(bot, msg.channel.id)
        assert DameCurieBot._should_live_reply(bot, msg) is True
        about = _plain_followup(content="curie is down right now")
        assert DameCurieBot._should_live_reply(bot, about) is True

    asyncio.run(run())


def test_pinging_someone_else_is_left_alone():
    """Named in a line @-ing somebody else: they are talking about him, not to him."""
    bot = _bot()
    alice = SimpleNamespace(id=99, display_name="Alice")
    msg = _plain_followup(content="curie is why you don't have access")
    msg.mentions = [alice]

    async def run():
        DameCurieBot._arm_conversation_watch(bot, msg.channel.id)
        assert DameCurieBot._addressing_someone_else(bot, msg) is True
        assert DameCurieBot._should_live_reply(bot, msg) is False

    asyncio.run(run())


def test_mention_still_counts_as_addressed():
    bot = _bot()
    msg = _plain_followup(content="ok")
    msg.mentions = [bot.user]
    assert DameCurieBot._directly_addressed(bot, msg) is True
    assert DameCurieBot._should_live_reply(bot, msg) is True


def test_watch_prompt_says_channel_posts_are_room_chat():
    bot = _bot()
    msg = _plain_followup(content="lol")

    async def run():
        DameCurieBot._arm_conversation_watch(bot, msg.channel.id)
        lines = DameCurieBot._conversation_watch_prompt(bot, msg, msg.channel.id)
        text = " ".join(lines).lower()
        assert "posted to the channel" in text
        assert "not a ping" in text
        parent = SimpleNamespace(
            id=11,
            author=SimpleNamespace(id=99, display_name="Alice"),
            content="hello",
        )
        reply = _plain_followup(
            content="yeah",
            reference=SimpleNamespace(resolved=parent, message_id=11),
        )
        lines = DameCurieBot._conversation_watch_prompt(bot, reply, reply.channel.id)
        text = " ".join(lines).lower()
        assert "reply to someone else" in text
        ping = _plain_followup(content="hey")
        ping.mentions = [SimpleNamespace(id=99, display_name="Alice")]
        lines = DameCurieBot._conversation_watch_prompt(bot, ping, ping.channel.id)
        text = " ".join(lines).lower()
        assert "mentioned someone else" in text

    asyncio.run(run())


def test_watch_debounce_collapses_a_burst_into_one_reply():
    bot = _bot()
    handled = []

    async def handle(message, content=None):
        handled.append(getattr(message, "content", ""))

    bot._handle_message = handle

    async def run():
        DameCurieBot._arm_conversation_watch(bot, 1506001126426808511)
        first = _plain_followup(content="hey curie")
        second = _plain_followup(content="lol")
        await DameCurieBot._maybe_live_reply(bot, first, first.content)
        # "lol" is below the bar on its own, but it still stretches the timer
        # and joins the burst, so the one turn sees the whole moment.
        await DameCurieBot._maybe_live_reply(bot, second, second.content)
        assert handled == []
        await asyncio.sleep(0.25)
        assert handled == ["hey curie"]
        assert len(getattr(first, "_watch_burst", []) or []) == 2

    asyncio.run(run())


def test_watch_prompt_includes_the_quiet_burst():
    bot = _bot()
    first = _plain_followup(content="hey curie what was that file")
    first.id = 1
    second = _plain_followup(content="lol")
    second.id = 2
    second._watch_followup = True
    second._watch_burst = [first, second]

    async def run():
        DameCurieBot._arm_conversation_watch(bot, second.channel.id)
        text = "\n".join(
            DameCurieBot._conversation_watch_prompt(bot, second, second.channel.id)
        )
        assert "Quiet burst in this room" in text
        assert "hey curie what was that file" in text
        assert "stay on it" in text.lower()

    asyncio.run(run())


def test_watch_debounce_still_shows_an_aside():
    bot = _bot()
    handled = []

    async def handle(message, content=None):
        handled.append(getattr(message, "content", ""))

    bot._handle_message = handle

    async def run():
        DameCurieBot._arm_conversation_watch(bot, 1506001126426808511)
        ping = _plain_followup(content="hey curie")
        aside = _plain_followup(content="that's why they don't have access to curie")
        await DameCurieBot._maybe_live_reply(bot, ping, ping.content)
        await DameCurieBot._maybe_live_reply(bot, aside, aside.content)
        await asyncio.sleep(0.25)
        assert handled == ["that's why they don't have access to curie"]

    asyncio.run(run())


def test_reply_relation_includes_quote():
    bit = _reply_relation_bit(
        {
            "reply_to_author": "Alice",
            "reply_to_author_id": "99",
            "reply_to_self": False,
            "reply_to_content": "  i already   said that  ",
        }
    )
    assert bit == 'replying to="Alice(99)", quote="i already said that"'
    self_bit = _reply_relation_bit(
        {
            "reply_to_author": "Curie",
            "reply_to_author_id": "1",
            "reply_to_self": True,
            "reply_to_content": "hey",
        }
    )
    assert self_bit == 'replying to="you/Dame Curie(1)", quote="hey"'
    # A double quote in a name or quote becomes a single quote; an empty
    # quote and a missing id leave their parts out.
    assert _reply_relation_bit(
        {"reply_to_author": 'Ann "Bee"', "reply_to_author_id": "7",
         "reply_to_content": 'say "hi"'}
    ) == "replying to=\"Ann 'Bee'(7)\", quote=\"say 'hi'\""
    assert _reply_relation_bit({"reply_to_author": "Bob"}) == 'replying to="Bob"'
    # The planner activity tags never use the send_message argument name
    # reply_to.
    bot_user = SimpleNamespace(id=1)
    tags = _message_relation_tags(
        SimpleNamespace(author=SimpleNamespace(id=7, bot=False), mentions=[]),
        bot_user=bot_user,
        reply=SimpleNamespace(author=SimpleNamespace(id=1), content="hey"),
    )
    assert 'replying_to=you/Dame Curie(1) "hey"' in tags
    assert "addressed_to=[reply:you/Dame Curie(1)]" in tags
    own_tags = _message_relation_tags(
        SimpleNamespace(
            author=SimpleNamespace(id=1, bot=True),
            mentions=[SimpleNamespace(id=7, display_name="Alice")],
        ),
        bot_user=bot_user,
        reply=SimpleNamespace(author=SimpleNamespace(id=7), content="ok"),
    )
    assert not [tag for tag in own_tags if tag.startswith(("replying_to", "mentions"))]
    line = _format_memory_context_line(
        {
            "author": "Alice", "author_id": "99", "content": "ok",
            "reply_to_author": "Curie", "reply_to_author_id": "1",
            "reply_to_self": True, "reply_to_content": "hey",
            "mentions": [{"name": "Bob", "id": "2"}, {"name": 'C "D"', "id": "3"}],
        },
        bot_user=bot_user,
    )
    assert line.endswith(
        'Alice(99) {replying to="you/Dame Curie(1)", quote="hey", '
        "mentions=\"@Bob(2), @C 'D'(3)\"}: ok"
    )
    own = _format_memory_context_line(
        {
            "author": "Curie", "author_id": "1", "content": "sure",
            "reply_to_author": "Alice", "reply_to_author_id": "99",
            "mentions": [{"name": "Alice", "id": "99"}],
        },
        bot_user=bot_user,
    )
    assert own.endswith("You/Dame Curie(1): sure")


def test_memory_lock_timeout_is_bounded():
    """The lock now guards only the memory write, so the wait stays short."""
    bot = _bot()
    assert DameCurieBot._channel_lock_timeout(bot) == 15.0
    bot._control["channel_lock_timeout_seconds"] = 120
    assert DameCurieBot._channel_lock_timeout(bot) == 60.0
    bot._control["channel_lock_timeout_seconds"] = 1
    assert DameCurieBot._channel_lock_timeout(bot) == 3.0


def test_watch_chatter_does_not_interrupt_inflight():
    bot = _bot()
    fake = SimpleNamespace(done=lambda: False)

    async def run():
        chatter = _plain_followup(content="lol")
        cid = str(chatter.channel.id)
        bot._active_requests[cid] = fake
        bot._active_request_user[cid] = str(chatter.author.id)
        DameCurieBot._arm_conversation_watch(bot, chatter.channel.id)
        ping = _plain_followup(content=f"<@{bot.user.id}> make it a cat")
        ping.mentions = [bot.user]
        # It does not even earn a turn now, let alone cancel the running one.
        assert DameCurieBot._should_live_reply(bot, chatter) is False
        assert DameCurieBot._should_interrupt_inflight(bot, chatter) is False
        assert DameCurieBot._should_interrupt_inflight(bot, ping) is True

    asyncio.run(run())


def test_a_busy_room_queues_the_ping_instead_of_dropping_it():
    """The old path stored the message and forfeited the reply."""
    bot = _bot()
    handled = []
    release = asyncio.Event()

    async def handle(message, content=None):
        handled.append(content)
        if len(handled) == 1:
            await release.wait()

    bot._handle_message = handle

    async def run():
        first = _plain_followup(content=f"<@{bot.user.id}> make an image of a cat")
        first.mentions = [bot.user]
        first.id = 1
        DameCurieBot._arm_conversation_watch(bot, first.channel.id)
        await DameCurieBot._maybe_live_reply(bot, first, "make an image of a cat")
        for _ in range(10):
            await asyncio.sleep(0)
            if handled:
                break
        assert handled == ["make an image of a cat"]

        # Second ping arrives while the first turn is still running.
        second = _plain_followup(content=f"<@{bot.user.id}> actually a dog")
        second.mentions = [bot.user]
        second.id = 2
        await DameCurieBot._maybe_live_reply(bot, second, "actually a dog")
        assert bot._reply_queue.depth(str(second.channel.id)) == 1

        release.set()
        for _ in range(200):
            await asyncio.sleep(0)
            if len(handled) == 2:
                break
        assert handled == ["make an image of a cat", "actually a dog"]

    asyncio.run(run())


def test_bare_mention_is_a_ping_with_no_text():
    bot = _bot()
    msg = _plain_followup(content=f"<@{bot.user.id}>")
    msg.mentions = [bot.user]
    assert DameCurieBot._content_without_self_mention(bot, msg.content) == ""
    assert DameCurieBot._is_bare_ping(bot, msg) is True
    assert DameCurieBot._is_bare_ping(bot, msg, "") is True
    msg.content = f"<@{bot.user.id}> hey"
    assert DameCurieBot._is_bare_ping(bot, msg) is False


def test_bare_ping_with_an_attachment_is_not_empty():
    bot = _bot()
    msg = _plain_followup(content=f"<@{bot.user.id}>")
    msg.mentions = [bot.user]
    msg.attachments = [SimpleNamespace(filename="pic.png")]
    assert DameCurieBot._is_bare_ping(bot, msg) is False


def test_watch_prompt_names_who_is_typing():
    bot = _bot()
    msg = _plain_followup()
    channel = msg.channel
    user = SimpleNamespace(
        id=1471821513824014480, display_name="Z3ki", name="z3ki", bot=False
    )
    DameCurieBot._note_typing(bot, channel, user)
    lines = DameCurieBot._conversation_watch_prompt(bot, msg, channel.id)
    assert any("Z3ki(1471821513824014480) is typing" in line for line in lines)
    assert any("Wait for them to send" in line for line in lines)
    DameCurieBot._clear_typing(bot, channel.id, user.id)
    assert DameCurieBot._conversation_watch_prompt(bot, msg, channel.id) == []


def test_typing_expires_and_ignores_self_and_bots():
    bot = _bot()
    channel = SimpleNamespace(id=1506001126426808511)
    human = SimpleNamespace(id=7, display_name="Alice", name="alice", bot=False)
    DameCurieBot._note_typing(bot, channel, human)
    assert DameCurieBot._typing_in_channel(bot, channel.id)[0]["name"] == "Alice"
    DameCurieBot._note_typing(
        bot, channel, SimpleNamespace(id=bot.user.id, display_name="Curie", bot=False)
    )
    DameCurieBot._note_typing(
        bot, channel, SimpleNamespace(id=99, display_name="Botty", bot=True)
    )
    assert [p["id"] for p in DameCurieBot._typing_in_channel(bot, channel.id)] == ["7"]
    bot._typing_users[str(channel.id)]["7"]["expires_at"] = 0
    assert DameCurieBot._typing_in_channel(bot, channel.id) == []


def test_quiet_burst_preview_counts_tokens_and_marks_omissions() -> None:
    """Keep compact phrases and label a dense line cut by the watch budget."""
    from context_tokens import token_prefix

    compact = "a" * 310
    dense = "🪿🎷" * 90
    first = _plain_followup(content=compact)
    last = _plain_followup(content=dense)
    last._watch_burst = [first, last]
    lines = "\n".join(DameCurieBot._watch_burst_prompt_lines(_bot(), last))
    assert compact in lines
    assert token_prefix(dense, 96, "…") in lines and dense not in lines
