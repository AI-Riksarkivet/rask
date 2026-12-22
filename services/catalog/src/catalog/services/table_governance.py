"""What governs a table, read by its uuid when a commit judges the version it commits.

A commit reads it as late as it can, so a data contract set before the judging binds the commit.
"""

from pydantic import BaseModel, ConfigDict
from sqlmodel.ext.asyncio.session import AsyncSession

from catalog.services import contracts


class TableGovernance(BaseModel):
    """The rows that govern one table, as one read found them."""

    model_config = ConfigDict(frozen=True)

    contract: contracts.ContractRecord | None = None


async def read_governance(session: AsyncSession, table_uuid: str) -> TableGovernance:
    """What governs the table `table_uuid` now."""
    return TableGovernance(contract=await contracts.held(session, table_uuid))
