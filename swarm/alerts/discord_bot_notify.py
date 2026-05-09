"""One-shot Discord ping using the **bot** token (not the webhook).

Posts to a text channel by snowflake id. If ``DISCORD_MENTION_USER_ID`` (or the
configured env) is set, the message is prefixed with ``<@id>`` so you get a
ping. Use this when SMTP is blocked or you prefer in-server notifications::

    python -m swarm notify \"Build finished — see README\"

Requires:

* ``DISCORD_BOT_TOKEN`` — same bot as ``swarm discord``.
* ``DISCORD_NOTIFY_CHANNEL_ID`` — right-click channel → Copy Channel ID
  (Developer Mode on). The bot must be a member of that server with **Send
  Messages** in that channel.

Does **not** require ``swarm discord`` to be running; this process logs in,
sends once, and disconnects.
"""

from __future__ import annotations

import asyncio
import io
import os
from pathlib import Path
from typing import Optional

from dotenv import load_dotenv

from swarm.config import REPO_ROOT, Config


def _normalize_discord_id(raw: str) -> str:
    """Strip common .env / paste cruft so ``isdigit`` matches Discord snowflakes."""
    s = raw.strip()
    for ch in ("\ufeff", "\u200b", "\xa0"):
        s = s.replace(ch, "")
    s = s.strip()
    if len(s) >= 2 and s[0] == s[-1] and s[0] in "\"'":
        s = s[1:-1].strip()
    return s.strip()


def split_discord_chunks(text: str, first_limit: int, rest_limit: int) -> list[str]:
    """Split long text into Discord-safe lengths (prefer newline breaks).

    ``first_limit`` accounts for a mention prefix on the first message only.
    """
    text = (text or "").rstrip()
    if not text:
        return []
    chunks: list[str] = []
    pos = 0
    use_first = True
    while pos < len(text):
        limit = first_limit if use_first else rest_limit
        use_first = False
        end = min(pos + limit, len(text))
        if end < len(text):
            search_lo = pos + max(256, limit // 4)
            nl = text.rfind("\n", search_lo, end)
            if nl != -1 and nl > pos:
                end = nl + 1
        chunk = text[pos:end]
        if chunk.strip():
            chunks.append(chunk)
        pos = end
    return chunks


def _load_notify_context(cfg: Config, *, mention: bool) -> tuple[str, int, str]:
    """Return ``(token, channel_id_int, mention_prefix)``."""
    load_dotenv(REPO_ROOT / ".env", override=True)

    token = os.environ.get(cfg.alerts.discord_bot_token_env, "").strip()
    ch_key = cfg.alerts.discord_notify_channel_env
    ch_raw = _normalize_discord_id(os.environ.get(ch_key, ""))
    uid = (
        _normalize_discord_id(os.environ.get(cfg.alerts.discord_mention_user_id_env, ""))
        if mention
        else ""
    )

    if not token:
        raise RuntimeError(
            f"{cfg.alerts.discord_bot_token_env} is not set. "
            "Same token as `swarm discord`."
        )
    if not ch_raw or not ch_raw.isdigit():
        raise RuntimeError(
            f"{ch_key} must be set to a numeric Discord channel id (right-click "
            "channel → Copy Channel ID). If it is already in `.env`, check that "
            "no empty user/system env variable with the same name is blocking "
            "`python-dotenv` (this command reloads `.env` with override). "
            "The value must be digits only."
        )

    mention_prefix = f"<@{uid}> " if (mention and uid and uid.isdigit()) else ""
    return token, int(ch_raw), mention_prefix


def _maintainer_attachment_files(paths: list[Path]) -> list:
    """Build ``discord.File`` list from log paths with readable download names."""
    import discord

    name_map = {
        "last_agent_stdout.txt": "maintainer_agent_stdout.txt",
        "last_agent_stderr.txt": "maintainer_agent_stderr.txt",
    }
    out = []
    for p in paths[:10]:
        if not p.is_file() or p.stat().st_size <= 0:
            continue
        data = p.read_bytes()
        fname = name_map.get(p.name, p.name)
        out.append(discord.File(io.BytesIO(data), filename=fname))
    return out


async def _send_message(*, token: str, channel_id: int, content: str) -> None:
    import discord

    class NotifyClient(discord.Client):
        def __init__(self, cid: int, text: str, **kwargs):
            super().__init__(**kwargs)
            self._cid = cid
            self._text = text
            self._err: Optional[BaseException] = None

        async def on_ready(self) -> None:
            try:
                ch = self.get_channel(self._cid)
                if ch is None:
                    ch = await self.fetch_channel(self._cid)
                await ch.send(self._text[:2000])
            except BaseException as e:
                self._err = e
            finally:
                await self.close()

    client = NotifyClient(channel_id, content, intents=discord.Intents.default())
    try:
        await client.start(token)
    finally:
        try:
            await client.close()
        except BaseException:
            pass
    if client._err is not None:
        raise client._err


async def _send_chunked_messages(
    *,
    token: str,
    channel_id: int,
    chunks: list[str],
    mention_prefix: str,
) -> None:
    import discord

    class ChunkNotifyClient(discord.Client):
        def __init__(self, cid: int, parts: list[str], mp: str, **kwargs):
            super().__init__(**kwargs)
            self._cid = cid
            self._parts = parts
            self._mp = mp
            self._err: Optional[BaseException] = None

        async def on_ready(self) -> None:
            try:
                ch = self.get_channel(self._cid)
                if ch is None:
                    ch = await self.fetch_channel(self._cid)
                for i, part in enumerate(self._parts):
                    prefix = self._mp if i == 0 else ""
                    body = (prefix + part).strip()
                    if not body:
                        continue
                    await ch.send(body[:2000])
            except BaseException as e:
                self._err = e
            finally:
                await self.close()

    client = ChunkNotifyClient(
        channel_id, chunks, mention_prefix, intents=discord.Intents.default()
    )
    try:
        await client.start(token)
    finally:
        try:
            await client.close()
        except BaseException:
            pass
    if client._err is not None:
        raise client._err


async def _send_chunked_with_attachments(
    *,
    token: str,
    channel_id: int,
    chunks: list[str],
    mention_prefix: str,
    attachment_paths: list[Path],
) -> None:
    import discord

    class AttachChunkNotifyClient(discord.Client):
        def __init__(
            self,
            cid: int,
            parts: list[str],
            mp: str,
            apaths: list[Path],
            **kwargs,
        ):
            super().__init__(**kwargs)
            self._cid = cid
            self._parts = parts
            self._mp = mp
            self._apaths = apaths
            self._err: Optional[BaseException] = None

        async def on_ready(self) -> None:
            try:
                ch = self.get_channel(self._cid)
                if ch is None:
                    ch = await self.fetch_channel(self._cid)
                files = _maintainer_attachment_files(self._apaths)
                attached = False
                for i, part in enumerate(self._parts):
                    prefix = self._mp if i == 0 else ""
                    body = (prefix + part).strip()
                    if i == 0 and files:
                        fallback = "**trading-swarm maintainer** — transcript attached (.txt)."
                        await ch.send(
                            (body or fallback)[:2000],
                            files=files,
                        )
                        attached = True
                    elif body:
                        await ch.send(body[:2000])
                if files and not attached:
                    fallback = "**trading-swarm maintainer** — transcript attached (.txt)."
                    await ch.send(fallback[:2000], files=files)
            except BaseException as e:
                self._err = e
            finally:
                await self.close()

    client = AttachChunkNotifyClient(
        channel_id,
        chunks,
        mention_prefix,
        attachment_paths,
        intents=discord.Intents.default(),
    )
    try:
        await client.start(token)
    finally:
        try:
            await client.close()
        except BaseException:
            pass
    if client._err is not None:
        raise client._err


def notify_via_discord_bot(cfg: Config, message: str, *, mention: bool = True) -> None:
    """Block until a single short message is posted (or raises)."""
    token, cid, mp = _load_notify_context(cfg, mention=mention)
    content = f"{mp}{message}".strip()
    asyncio.run(_send_message(token=token, channel_id=cid, content=content))


def notify_via_discord_bot_long(cfg: Config, message: str, *, mention: bool = True) -> None:
    """Post ``message``, splitting into multiple Discord messages when >2000 chars."""
    token, cid, mp = _load_notify_context(cfg, mention=mention)
    first_limit = max(256, 2000 - len(mp))
    chunks = split_discord_chunks(message, first_limit, 2000)
    if not chunks:
        return

    asyncio.run(
        _send_chunked_messages(
            token=token,
            channel_id=cid,
            chunks=chunks,
            mention_prefix=mp,
        )
    )


def notify_via_discord_bot_maintainer(
    cfg: Config,
    summary: str,
    attachment_paths: list[Path],
    *,
    mention: bool = True,
) -> None:
    """Post maintainer summary; attach Cursor agent transcripts as downloadable .txt files."""
    paths = [p for p in attachment_paths if isinstance(p, Path)]
    if not paths:
        notify_via_discord_bot_long(cfg, summary, mention=mention)
        return

    token, cid, mp = _load_notify_context(cfg, mention=mention)
    first_limit = max(256, 2000 - len(mp))
    chunks = split_discord_chunks(summary, first_limit, 2000)
    if not chunks:
        chunks = ["**trading-swarm maintainer** — transcript attached (.txt files)."]

    asyncio.run(
        _send_chunked_with_attachments(
            token=token,
            channel_id=cid,
            chunks=chunks,
            mention_prefix=mp,
            attachment_paths=paths,
        )
    )
