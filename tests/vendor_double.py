"""A credential vendor that keeps each ask and answers every one with the same session, which no store accepts. Set it
with `app.dependency_overrides[get_vendor]`."""

from collections.abc import Sequence
from typing import Any, Final

from pydantic import SecretStr

from catalog.core.vending import ReclaimScope, SessionTier, VendedSession
from lakehouse.storage.credential import S3KeyPair
from lakehouse.storage.objectfs import lance_storage_options
from lakehouse.storage.options import StorageOptions


__all__ = ["VENDED", "RecordingVendor"]

#: What every ask is answered with.
VENDED: Final = VendedSession(
    key_pair=S3KeyPair(access_key_id="AK", secret_access_key=SecretStr("SK"), session_token=SecretStr("ST")),
    endpoint=None,
    region="us-east-1",
    expires_at_millis=1,
)


class RecordingVendor:
    """Keeps every ask's arguments in `calls`, in order, and answers `VENDED`."""

    def __init__(self) -> None:
        self.calls: list[dict[str, Any]] = []

    def vend(
        self,
        *,
        table_location: str,
        tier: SessionTier,
        session_name: str,
        bases: Sequence[str] = (),
        data_directories: Sequence[str] = (),
        branch: str = "",
    ) -> VendedSession | None:
        """Keep an ask for a table's session."""
        self.calls.append(
            {
                "table_location": table_location,
                "tier": tier,
                "session_name": session_name,
                "bases": bases,
                "data_directories": data_directories,
                "branch": branch,
            }
        )
        return VENDED

    def vend_reclaim(self, scope: ReclaimScope, *, session_name: str) -> VendedSession | None:
        """Keep an ask for a reclaim session."""
        self.calls.append({"scope": scope, "session_name": session_name})
        return VENDED

    def policy_characters(self, *, table_location: str, tier: SessionTier, bases: Sequence[str] = (), data_directories: Sequence[str] = ()) -> int | None:
        """Answer that no policy is sent, so no location is too long."""
        return None

    def store_options(self) -> StorageOptions | None:
        """How a client reaches the store of `VENDED`."""
        return lance_storage_options("", None, VENDED.region)
