"""What governs a table, read when a commit judges the version it commits (ADR 0230): one read by the table's uuid, in
the catalog's database.

It holds the table's data contract (`catalog.services.contracts`), which every commit is judged by, read as late as the
commit can read it, so a contract set before the judging binds the commit. The table's trash state and its location's
claim join the same read when their records move into the database, so a commit reads what judges it in one step.
"""

from pydantic import BaseModel, ConfigDict
from sqlmodel.ext.asyncio.session import AsyncSession

from catalog.services import contracts


class TableGovernance(BaseModel):
    """The rows that govern one table, as one read found them."""

    model_config = ConfigDict(frozen=True)

    contract: contracts.ContractRecord | None = None


async def read_governance(session: AsyncSession, table_uuid: str) -> TableGovernance:
    """What governs the table ``table_uuid`` now."""
    return TableGovernance(contract=await contracts.held(session, table_uuid))
