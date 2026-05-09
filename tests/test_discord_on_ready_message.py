"""Optional Discord boot message (on first successful gateway ready)."""

from __future__ import annotations

import os
from pathlib import Path

import pytest

from swarm.config import load
from swarm.discord_bot import on_ready_channel_message_payload


@pytest.fixture()
def cfg(monkeypatch: pytest.MonkeyPatch) -> object:
    monkeypatch.chdir(Path(__file__).resolve().parents[1])
    os.environ["SWARM_CONFIG"] = str(
        Path(__file__).resolve().parents[1] / "config.example.toml"
    )
    return load()


def test_on_ready_payload_skips_when_message_env_empty(
    cfg: object, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("DISCORD_ON_READY_MESSAGE", raising=False)
    monkeypatch.setenv("DISCORD_NOTIFY_CHANNEL_ID", "934977882298662933")
    monkeypatch.delenv("DISCORD_MENTION_USER_ID", raising=False)
    assert on_ready_channel_message_payload(cfg) is None


def test_on_ready_payload_skips_when_channel_missing(
    cfg: object, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("DISCORD_ON_READY_MESSAGE", "swarm discord is up")
    monkeypatch.delenv("DISCORD_NOTIFY_CHANNEL_ID", raising=False)
    monkeypatch.delenv("DISCORD_MENTION_USER_ID", raising=False)
    assert on_ready_channel_message_payload(cfg) is None


def test_on_ready_payload_builds_content_and_channel(
    cfg: object, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("DISCORD_ON_READY_MESSAGE", "hello boot")
    monkeypatch.setenv("DISCORD_NOTIFY_CHANNEL_ID", "934977882298662933")
    monkeypatch.delenv("DISCORD_MENTION_USER_ID", raising=False)
    r = on_ready_channel_message_payload(cfg)
    assert r is not None
    content, channel_id, mention_uid = r
    assert channel_id == 934977882298662933
    assert content == "hello boot"
    assert mention_uid is None


def test_on_ready_payload_optional_mention_prefix(
    cfg: object, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("DISCORD_ON_READY_MESSAGE", "boot ok")
    monkeypatch.setenv("DISCORD_NOTIFY_CHANNEL_ID", "111")
    monkeypatch.setenv("DISCORD_MENTION_USER_ID", "222")
    r = on_ready_channel_message_payload(cfg)
    assert r is not None
    content, channel_id, mention_uid = r
    assert channel_id == 111
    assert mention_uid == 222
    assert content.startswith("<@222> ")
    assert "boot ok" in content
