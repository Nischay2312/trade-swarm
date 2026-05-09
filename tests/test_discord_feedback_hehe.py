"""Regression: Discord `/feedback` operator ack phrase."""

from swarm.discord_bot import (
    feedback_includes_hehe_boiii_ack_phrase,
    feedback_includes_manas_good_boy_ack_phrase,
    feedback_includes_manas_smart_boy_ack_phrase,
)


def test_hehe_boiii_in_quotes_matches() -> None:
    msg = (
        'if the agent can see this then make the discord bot '
        'reply me "HEHE BOIII"'
    )
    assert feedback_includes_hehe_boiii_ack_phrase(msg)


def test_extra_quotes_matches() -> None:
    """Trailing quote typo like some inbox transcripts still contains the phrase."""
    assert feedback_includes_hehe_boiii_ack_phrase(
        'if the agent can see this then make the discord bot reply me "HEHE BOIII""'
    )


def test_no_false_positive() -> None:
    assert not feedback_includes_hehe_boiii_ack_phrase(
        "close any AMZN scalp before noon"
    )


def test_manas_smart_boy_in_quotes_matches() -> None:
    msg = (
        'if you can read this then send a message on discord:: '
        '"MANAS IS A SMART BOY"'
    )
    assert feedback_includes_manas_smart_boy_ack_phrase(msg)


def test_manas_smart_boy_no_false_positive() -> None:
    assert not feedback_includes_manas_smart_boy_ack_phrase(
        "rotate TLS certs on the broker gateway"
    )


def test_manas_smart_boy_long_operator_prefix_matches() -> None:
    """Transcript-style line with preamble before the quoted phrase (inbox.jsonl)."""
    msg = (
        "i requested this previosu why si this not sent ,reply via discord message og the bot "
        "as i cna tread ur outptus otherwise!!: if you can read this then send a  message on "
        'discord:: "MANAS IS A SMART BOY"'
    )
    assert feedback_includes_manas_smart_boy_ack_phrase(msg)


def test_manas_good_boy_quoted_in_feedback_matches() -> None:
    assert feedback_includes_manas_good_boy_ack_phrase(
        'Use the bot to ping "Manas is a good boy!"'
    )


def test_manas_good_boy_no_false_positive() -> None:
    assert not feedback_includes_manas_good_boy_ack_phrase(
        "good boy protocol on the staging Redis"
    )
