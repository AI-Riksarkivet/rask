"""What a door filed before its change, as a test reaches it: rows of ``rask.events_owed`` written ``intended``, read and
made older than the lease as the server's superuser, so the relay judges them."""

from datetime import timedelta

import psycopg

from catalog.services import announcement_intents


def age_filings(database_url: str, *, by: timedelta = announcement_intents.LEASE * 2) -> None:
    """Make every event standing intended on the catalog's database ``by`` older (twice the lease unless given), as a door
    that stopped that long ago would have left it; the database's own clock is what the relay reads a filing's age off."""
    aged = by
    with psycopg.connect(database_url, autocommit=True) as superuser:
        superuser.execute("UPDATE rask.events_owed SET owed_at = owed_at - %s WHERE state = 'intended'", (aged,))


def filed_doors(database_url: str, target: str) -> list[str]:
    """The door of each event standing intended on the object ``target``, oldest written first."""
    with psycopg.connect(database_url, autocommit=True) as superuser:
        rows = superuser.execute(
            "SELECT evidence->>'door' FROM rask.events_owed WHERE state = 'intended' AND evidence->>'target' = %s ORDER BY seq", (target,)
        ).fetchall()
    return [door for (door,) in rows]
