"""The watch adapts to the room, and extraction stops keying off phrasing."""


from watch_policy import (
    REPLY_PRESSURE_THRESHOLD,
    AddressSignal,
    ExtractionContext,
    WatchState,
    debounce_seconds,
    describe_signal,
    extraction_score,
    name_mentioned,
    reply_pressure,
    should_extract,
    window_seconds,
)

BASE = 180.0


# --------------------------------------------------------------------------
# Watch window
# --------------------------------------------------------------------------


def test_disabling_the_watch_is_respected():
    assert window_seconds(WatchState(engaged_at=1.0), 0.0, 2.0) == 0.0


# --------------------------------------------------------------------------
# Debounce
# --------------------------------------------------------------------------


def test_the_wait_stays_inside_its_envelope():
    glacial = WatchState()
    for tick in range(6):
        glacial.observe_message(tick * 90.0)
    assert debounce_seconds(glacial, 1.0) <= 4.0


# --------------------------------------------------------------------------
# Reply pressure
# --------------------------------------------------------------------------


def test_a_hard_ping_is_always_maximum_pressure():
    ignored = WatchState(silent_streak=9)
    assert reply_pressure(AddressSignal(direct=True), ignored, 0.0, BASE) == 1.0


def test_a_bot_line_asks_nothing_of_him():
    assert reply_pressure(AddressSignal(from_bot=True), WatchState(), 0.0, BASE) == 0.0


def test_pressure_is_a_probability():
    for state in (WatchState(), WatchState(engaged_at=1.0, silent_streak=9)):
        for signal in (
            AddressSignal(),
            AddressSignal(names_him=True, soft=True, is_question=True),
            AddressSignal(reply_to_other=True, mentions_other=True, text_length=1),
        ):
            assert 0.0 <= reply_pressure(signal, state, 1.0, BASE) <= 1.0


def test_his_name_follows_a_rename_rather_than_a_word_list():
    assert name_mentioned("hey curie you there", ["Curie"]) is True
    assert name_mentioned("hey CURIE", ["curie"]) is True
    # Substring hits don't count: he is not being addressed here.
    assert name_mentioned("curieian physics", ["curie"]) is False
    # A one- or two-letter nickname is too noisy to match on.
    assert name_mentioned("ok", ["ok"]) is False


def test_the_prompt_states_the_situation_instead_of_repeating_the_rule():
    text = describe_signal(
        AddressSignal(reply_to_other=True),
        WatchState(spoke_at=900.0, silent_streak=2, interval_ema=3.0),
        0.31,
        1000.0,
    )
    assert "reply to someone else" in text
    assert "100s ago" in text
    assert "last 2 time(s)" in text
    assert "0.31" in text


# --------------------------------------------------------------------------
# Context extraction
# --------------------------------------------------------------------------


def test_reactions_are_not_worth_a_call():
    for chatter in ("lol", "ok", "hahahaha", "EZE", "k", "?"):
        assert should_extract(ExtractionContext(text=chatter)) is False


def test_an_admin_dm_is_the_highest_signal_channel_he_has():
    plain = ExtractionContext(text="switching us to Postgres next week")
    dm = ExtractionContext(
        text="switching us to Postgres next week", is_dm=True, author_is_admin=True
    )
    assert extraction_score(dm).value > extraction_score(plain).value


def test_media_alone_can_be_worth_a_look():
    assert extraction_score(ExtractionContext(text="", has_attachments=True)).value > 0


def test_threshold_is_a_parameter():
    from watch_policy import should_consider_reply

    assert should_consider_reply(0.5, 0.4) is True
    assert should_consider_reply(0.5, 0.6) is False
    assert should_consider_reply(0.0, 0.0) is True   # 0 = the old behaviour
    assert should_consider_reply(0.99, 1.0) is False  # 1 = pings only
    assert should_consider_reply(0.5, "nope") is (0.5 >= REPLY_PRESSURE_THRESHOLD)


def test_describe_signal_states_the_bar():
    text = describe_signal(
        AddressSignal(text_length=40), WatchState(), 0.12, 1000.0
    )
    assert "bar for speaking unprompted" in text
    assert "no_response" in text
