"""Reads and ages the events a door filed before its change (`rask.events_owed` rows still `intended`), as the superuser."""

from datetime import timedelta

import psycopg

from catalog.services import announcement_intents


def age_filings(database_url: str, *, by: timedelta = announcement_intents.LEASE * 2) -> None:
    """Make every intended event `by` older, as a door that stopped that long ago left it; the relay reads the age off the database's clock."""
    aged = by
    with psycopg.connect(database_url, autocommit=True) as superuser:
        superuser.execute("UPDATE rask.events_owed SET owed_at = owed_at - %s WHERE state = 'intended'", (aged,))


def filed_doors(database_url: str, target: str) -> list[str]:
    """The door of each event still intended on `target`, oldest first."""
    with psycopg.connect(database_url, autocommit=True) as superuser:
        rows = superuser.execute(
            "SELECT evidence->>'door' FROM rask.events_owed WHERE state = 'intended' AND evidence->>'target' = %s ORDER BY seq", (target,)
        ).fetchall()
    return [door for (door,) in rows]
