"""Discord `/model` formatter and model-id feedback detection."""

from swarm.config import AgentsConfig, Config
from swarm.discord_bot import feedback_asks_for_model_id_on_discord, format_model_slash_reply


def _cfg(agents: AgentsConfig) -> Config:
    return Config(agents=agents)


def test_format_model_slash_reply_lists_bridge() -> None:
    cfg = _cfg(
        AgentsConfig(backend="stub", model="composer-2", embedding_model="hash-stub")
    )
    body = format_model_slash_reply(cfg)
    assert "Discord bot" in body
    assert "`stub`" in body
    assert "`composer-2`" in body
    assert "hash-stub" in body


def test_feedback_model_id_question_matches() -> None:
    assert feedback_asks_for_model_id_on_discord(
        "tell me here on discord what is your model id"
    )


def test_feedback_model_id_long_operator_prefix_matches() -> None:
    """Transcript from inbox.jsonl / maintainer bundle — preamble before the question."""
    assert feedback_asks_for_model_id_on_discord(
        "tell me here on discord (figure out a way somehow to send a message on discord) "
        "what is your model id"
    )


def test_feedback_model_id_no_false_positive() -> None:
    assert not feedback_asks_for_model_id_on_discord("tune model id strings in the journal export")
