"""Tests for new-channel / ticket-channel detection and greetings."""

import channel_watch


def test_normal_channels_are_not_tickets():
    assert not channel_watch.is_ticket_channel("general-chat")
    assert not channel_watch.is_ticket_channel("music")
    assert not channel_watch.is_ticket_channel("code")
    assert not channel_watch.is_ticket_channel("random")
    assert not channel_watch.is_ticket_channel("")


def test_channel_kind():
    assert channel_watch.channel_kind("ticket-42") == "ticket"
    assert channel_watch.channel_kind("general") == "normal"


def test_greeting_is_short_and_on_point():
    g = channel_watch.greeting_for("ticket", "curie")
    assert "ticket" in g
    assert "curie" in g
    assert len(g) < 200


def test_default_ticket_greeting():
    assert channel_watch.default_ticket_greeting() is True
