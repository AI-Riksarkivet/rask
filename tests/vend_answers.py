"""The catalog's answer at its vend doors, built from the door's own response model, for a test of a client of them."""

from typing import Any

from catalog.schemas import CredentialResponse, VendedCredentials


def vended(storage_options: dict[str, str], *, location: str | None = None) -> dict[str, Any]:
    """A direct vend of `storage_options` for the table at `location`; a reclaim session names no location."""
    answer = CredentialResponse(mode="direct", credentials=VendedCredentials(storage_options=storage_options), location=location)
    return answer.model_dump(mode="json", exclude_none=True)
