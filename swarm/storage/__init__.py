"""Persistent storage for trading-swarm.

The journal (``swarm.storage.journal.Journal``) is the single source of
truth for everything the daemon does — bars cache, news, signals, fills,
positions, mark-to-market snapshots. It's a thin SQLite layer on purpose:
schema lives in ``schema.sql``, queries live in ``journal.py``.
"""

from swarm.storage.journal import Journal  # noqa: F401
