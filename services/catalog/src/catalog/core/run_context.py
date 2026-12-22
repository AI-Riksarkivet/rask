"""The run behind a write (its id, its job and the inputs it read), read from a request or a commit and stamped into one.

A client names its run in request headers at the catalog's own doors, or as `rask.*` transaction properties in the commit
it stages for `version/create`. Either way the committed version carries it. The run becomes the OpenLineage parent of the
commit's announcement, so its id must be a UUID and its job must have a namespace and a name.
"""

import json
from collections.abc import Mapping
from typing import Annotated, Final
from uuid import UUID

from lance_namespace import InvalidInputError
from pydantic import BaseModel, ConfigDict, Field, StringConstraints, ValidationError

from lakehouse.naming import PLATFORM_PREFIX
from lakehouse.process.correlation import current_traceparent


RUN_ID_HEADER: Final = "x-rask-run-id"
JOB_NAMESPACE_HEADER: Final = "x-rask-job-namespace"
JOB_HEADER: Final = "x-rask-job"
INPUTS_HEADER: Final = "x-rask-inputs"

RUN_ID_PROPERTY: Final = "rask.run_id"
JOB_NAMESPACE_PROPERTY: Final = "rask.job_namespace"
JOB_PROPERTY: Final = "rask.job"
#: A JSON array of `{"table": [<id segment>, ...], "version": <n>, "branch": <name>}`, without `branch` for main.
INPUTS_PROPERTY: Final = "rask.inputs"
#: The verified caller who committed. It can be trusted because the catalog refuses a commit naming anyone else.
AUTHOR_PROPERTY: Final = "rask.author"

# Only the catalog stamps the properties below. A client's commit naming one is refused.
#: The operation the commit is announced as, which Lance's own operation does not always tell: an `Update` may be a merge.
OPERATION_PROPERTY: Final = "rask.operation"
#: The caller's Idempotency-Key, by which a retry finds a write that landed and was never answered.
IDEMPOTENCY_KEY_PROPERTY: Final = "rask.idempotency_key"
#: What the keyed write answers besides its version, as a JSON object of response fields: an update's row counts cannot be
#: read off the version afterwards.
IDEMPOTENCY_ANSWER_PROPERTY: Final = "rask.idempotency_answer"
#: The W3C `traceparent` of the request that committed, so an announcement sent late still joins its trace.
TRACEPARENT_PROPERTY: Final = "rask.traceparent"
#: Which attempt of a create made the table's first version. The table's uuid does not tell: another request may have
#: written the same declared table.
CREATE_ATTEMPT_PROPERTY: Final = "rask.create_attempt"
#: What a catalog door stamps beside the run's own properties, for a reader of the run to set aside.
DOOR_PROPERTIES: Final = frozenset({OPERATION_PROPERTY, TRACEPARENT_PROPERTY, CREATE_ATTEMPT_PROPERTY})

#: Every `rask.*` transaction property a client's commit may carry.
PROPERTIES: Final = frozenset({RUN_ID_PROPERTY, JOB_NAMESPACE_PROPERTY, JOB_PROPERTY, INPUTS_PROPERTY, AUTHOR_PROPERTY})

#: The most inputs a run may name; each costs one authorization check on the commit path.
MAX_INPUTS: Final = 64

type _Name = Annotated[str, StringConstraints(min_length=1, max_length=256, pattern=r"^[^\x00-\x1f\x7f]+$")]


class RunInput(BaseModel):
    """One table the run read, at the version it read."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    table: Annotated[list[_Name], Field(min_length=1)]
    version: Annotated[int, Field(ge=1)]
    branch: _Name | None = None


class RunContext(BaseModel):
    """The writer's own OpenLineage run behind one commit, and the job it is a run of."""

    model_config = ConfigDict(frozen=True)

    run_id: UUID
    job_namespace: _Name
    job: _Name
    inputs: Annotated[tuple[RunInput, ...], Field(max_length=MAX_INPUTS)] = ()

    def properties(self, *, author: str | None) -> dict[str, str]:
        """The transaction properties that carry this run in a commit made by `author`."""
        stamped = {RUN_ID_PROPERTY: str(self.run_id), JOB_NAMESPACE_PROPERTY: self.job_namespace, JOB_PROPERTY: self.job}
        if author is not None:
            stamped[AUTHOR_PROPERTY] = author
        if self.inputs:
            stamped[INPUTS_PROPERTY] = json.dumps([entry.model_dump(exclude_none=True) for entry in self.inputs], separators=(",", ":"))
        return stamped


def _parse(run_id: str | None, job_namespace: str | None, job: str | None, *, inputs: str | None, where: str) -> RunContext | None:
    if run_id is None:
        if job_namespace is not None or job is not None or inputs is not None:
            raise InvalidInputError(f"{where} names a job or inputs but no run id")
        return None
    try:
        listed = json.loads(inputs) if inputs is not None else []
    except (ValueError, RecursionError) as exc:
        raise InvalidInputError(f"{where}: the inputs are not JSON") from exc
    if not isinstance(listed, list):
        raise InvalidInputError(f"{where}: the inputs are a JSON array of {{table, version, branch}}")
    try:
        return RunContext.model_validate({"run_id": run_id, "job_namespace": job_namespace, "job": job, "inputs": listed})
    except ValidationError as exc:
        first = exc.errors(include_url=False, include_input=False)[0]
        field = ".".join(str(part) for part in first["loc"])
        raise InvalidInputError(f"{where}: {field}: {first['msg']}") from exc


def from_headers(headers: Mapping[str, str]) -> RunContext | None:
    """The run a request's headers name, or `None` when they name none.

    Raises:
        InvalidInputError: A value is malformed, or the headers name only part of a run.
    """
    return _parse(
        headers.get(RUN_ID_HEADER), headers.get(JOB_NAMESPACE_HEADER), headers.get(JOB_HEADER), inputs=headers.get(INPUTS_HEADER), where="the request's Context"
    )


def from_properties(properties: Mapping[str, str] | None) -> RunContext | None:
    """The run a client's commit names in its transaction properties, or `None` when it names none.

    Raises:
        InvalidInputError: A value is malformed, the properties name only part of a run, or one is a `rask.*` key a
            client's commit may not carry.
    """
    if not properties:
        return None
    foreign = sorted(key for key in properties if key.startswith(PLATFORM_PREFIX) and key not in PROPERTIES)
    if foreign:
        raise InvalidInputError(f"commit refused: the rask.* transaction properties a commit may carry are {sorted(PROPERTIES)}, not {foreign}")
    return _parse(
        properties.get(RUN_ID_PROPERTY),
        properties.get(JOB_NAMESPACE_PROPERTY),
        properties.get(JOB_PROPERTY),
        inputs=properties.get(INPUTS_PROPERTY),
        where="the commit's transaction properties",
    )


def commit_properties(run: RunContext | None, *, author: str | None, operation: str) -> dict[str, str]:
    """The transaction properties a catalog door stamps on its commit, with the current request's trace.

    `author` is `None` only where the catalog authenticates nobody.
    """
    stamped = run.properties(author=author) if run is not None else ({AUTHOR_PROPERTY: author} if author is not None else {})
    traceparent = current_traceparent()
    return {**stamped, OPERATION_PROPERTY: operation, **({TRACEPARENT_PROPERTY: traceparent} if traceparent is not None else {})}


def require_caller_authored(properties: Mapping[str, str], *, caller: str | None) -> None:
    """Refuse a client's commit whose `rask.author` is not the verified `caller`.

    A commit naming no author passes, since a compaction cannot carry one (pylance 13); the catalog records the caller
    itself. `caller` is `None` where the catalog authenticates nobody, and then nothing is compared.

    Raises:
        InvalidInputError: The commit names another author.
    """
    if caller is None:
        return
    author = properties.get(AUTHOR_PROPERTY)
    if author is not None and author != caller:
        raise InvalidInputError(f"commit refused: {AUTHOR_PROPERTY} names {author!r}, but the commit is {caller!r}'s; it names the verified caller")
