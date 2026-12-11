"""The run a governed write names: its id, its job and the inputs it read (ADR 0156 C2, ADR 0157, [[LH-225]]).

The run is the commit's OpenLineage parent ([[LH-554]]): its id is a UUID and its job is named by a namespace and a name,
as the spec's ``ParentRunFacet`` requires (``run.runId`` of ``format: uuid``, ``job.namespace`` and ``job.name``), so the
catalog's announcement of the commit names the writer's own run where a graph backend links the two (Marquez 0.51.1 keys
a parent run by that triple, ``Utils.findParentRunUuid``). A run naming part of that triple is refused.

Provenance travels in the spec ``Context`` (``lance_docs/ns_catalog/spec.yaml`` § Context): a client's
``header.<name>`` entry reaches the catalog as the request header ``<name>``. On its own write doors the catalog
reads the run from those headers and stamps it into the commit as Lance transaction properties; a stock client
committing through ``version/create`` writes the same properties into its staged manifest itself, and the catalog
reads them there. Either way the committed manifest carries the run, so a crash after the commit loses nothing a
reader of the version's transaction cannot recover.

``rask.author`` names who committed: the verified caller, which the catalog stamps on every commit its own doors make and
refuses any other value of at ``version/create``. A property any committer can write proves who wrote it only because of
that refusal. A stock client's commit that names no author (a compaction cannot, pylance 13.0.0) has its caller recorded
by the catalog before it finalizes (``lakehouse.records.commit_records``). Every version therefore names its author,
which is what lets the catalog announce a commit whose announcement was lost from its version log alone
(``catalog.services.commit_reconcile``), on behalf of that author ([[LH-497]]).

``rask.operation`` is the lineage operation a catalog door's commit is announced as, which Lance's own operation does not
always tell (an ``Update`` is an update or a merge, a ``Project`` a drop or a rename). Only the catalog's doors stamp it:
a stock client's commit is named from its Lance operation, and ``version/create`` refuses one naming it.

The run's properties and the author are the only ``rask.*`` keys a stock client's commit may carry. ``rask.inputs`` is a JSON array of
``{"table": [<id segment>, ...], "version": <n>, "branch": <name>}``, ``branch`` omitted for main: the table is the
spec identifier as a list of names, so reading it needs no delimiter.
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
INPUTS_PROPERTY: Final = "rask.inputs"
AUTHOR_PROPERTY: Final = "rask.author"
OPERATION_PROPERTY: Final = "rask.operation"
#: The caller's Idempotency-Key, by its scope, on a keyed table write's commit: the record a takeover of the key reads to
#: find a write that landed and was never answered ([[LH-577]]). The catalog's own; no stock commit may carry it.
IDEMPOTENCY_KEY_PROPERTY: Final = "rask.idempotency_key"
#: Beside the key, what the keyed write answers besides its version, as a JSON object of the door's response fields: an
#: update's or a merge's row counts are measured while the commit is planned and cannot be read off the version
#: afterwards. The catalog's own; no stock commit may carry it.
IDEMPOTENCY_ANSWER_PROPERTY: Final = "rask.idempotency_answer"
#: The W3C ``traceparent`` of the request whose door made the commit (ADR 0209): the trace the commit's announcement is
#: made in, read back by the reconcile that announces a commit whose announcement was lost, so the late announcement
#: joins the request's trace. The catalog's own; a stock client's commit through ``version/create`` carries none, and
#: its announcement is made in that request's trace.
TRACEPARENT_PROPERTY: Final = "rask.traceparent"
#: The attempt a create door made a table's first version in: what the relay of events owed judges that create's
#: ``table_created`` by, since another request's write of the same declared table resolves the name to the same uuid.
#: The catalog's own; no stock commit may carry it.
CREATE_ATTEMPT_PROPERTY: Final = "rask.create_attempt"
#: What a catalog door stamps on its commit beside the run's own properties: a reader of the run sets them aside.
DOOR_PROPERTIES: Final = frozenset({OPERATION_PROPERTY, TRACEPARENT_PROPERTY, CREATE_ATTEMPT_PROPERTY})

#: Every ``rask.*`` transaction property a stock client's commit may carry.
PROPERTIES: Final = frozenset({RUN_ID_PROPERTY, JOB_NAMESPACE_PROPERTY, JOB_PROPERTY, INPUTS_PROPERTY, AUTHOR_PROPERTY})

#: Each input is one FGA check on the commit path, so the list is bounded.
MAX_INPUTS: Final = 64

type _Name = Annotated[str, StringConstraints(min_length=1, max_length=256, pattern=r"^[^\x00-\x1f\x7f]+$")]


class RunInput(BaseModel):
    """One table the run read, at the version it read."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    table: Annotated[list[_Name], Field(min_length=1)]
    version: Annotated[int, Field(ge=1)]
    branch: _Name | None = None


class RunContext(BaseModel):
    """The run behind one commit: the writer's own OpenLineage run, and the job it is a run of."""

    model_config = ConfigDict(frozen=True)

    run_id: UUID
    job_namespace: _Name
    job: _Name
    inputs: Annotated[tuple[RunInput, ...], Field(max_length=MAX_INPUTS)] = ()

    def properties(self, *, author: str | None) -> dict[str, str]:
        """The ``rask.*`` transaction properties that carry this run in a commit made by ``author``."""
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
    """The run a request's Context names, or ``None`` when it names none.

    Raises:
        InvalidInputError: The headers name a job or inputs without a run id, a run id that is no UUID or without its
            job's namespace and name, or one of them is malformed.
    """
    return _parse(
        headers.get(RUN_ID_HEADER), headers.get(JOB_NAMESPACE_HEADER), headers.get(JOB_HEADER), inputs=headers.get(INPUTS_HEADER), where="the request's Context"
    )


def from_properties(properties: Mapping[str, str] | None) -> RunContext | None:
    """The run a commit's transaction properties name, or ``None`` when they name none.

    Raises:
        InvalidInputError: A ``rask.*`` key other than the run's own is present, a job or inputs are named without a
            run id, a run id is no UUID or names no job namespace and name, or one of them is malformed.
    """
    properties = properties or {}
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
    """The transaction properties a catalog door stamps on its commit of ``operation`` by ``author``, with ``run``'s when
    it names one and the trace of the request it is made in. ``author`` is ``None`` only where the catalog authenticates
    nobody."""
    stamped = run.properties(author=author) if run is not None else ({AUTHOR_PROPERTY: author} if author is not None else {})
    traceparent = current_traceparent()
    return {**stamped, OPERATION_PROPERTY: operation, **({TRACEPARENT_PROPERTY: traceparent} if traceparent is not None else {})}


def require_caller_authored(properties: Mapping[str, str], *, caller: str | None) -> None:
    """Refuse a staged commit whose ``rask.author`` is not the verified ``caller``.

    A commit naming no author is admitted: a stock compaction cannot carry one, and the catalog records the caller as
    its author before it finalizes (`lakehouse.records.commit_records`, [[LH-497]]). ``caller`` is ``None`` when the
    catalog authenticates nobody, and then there is no one to compare with.

    Raises:
        InvalidInputError: The commit names an author other than the caller.
    """
    if caller is None:
        return
    author = properties.get(AUTHOR_PROPERTY)
    if author is not None and author != caller:
        raise InvalidInputError(f"commit refused: {AUTHOR_PROPERTY} names {author!r}, but the commit is {caller!r}'s; it names the verified caller")
