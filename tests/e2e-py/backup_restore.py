"""Writes to an estate after its backup, and checks after the restore that it reads as it did at the backup.

`scripts/backup_restore.sh` runs each phase as a command, on the estate that `upgrade_from_previous.py seed` made and
recorded before the backup. A phase that finds a difference names every one and exits with 1.
"""

import argparse
import sys
from collections.abc import Sequence
from pathlib import Path
from typing import Final

import lance_namespace
from pydantic import BaseModel, ConfigDict
from upgrade_from_previous import (
    DAILY,
    DOOMED,
    ESTATE_ROOT,
    ESTATE_WAREHOUSE,
    EVENTS,
    PROJECT,
    RAW,
    RESTORED,
    DifferenceError,
    DoorError,
    Estate,
    Pod,
    Seeded,
    audit_report,
    commit_run,
    differences,
    findings_of,
    id_of,
    move_the_trash,
    path,
    read_estate,
    read_the_run,
    read_the_write,
    require,
    signed_in,
    table_state,
    tuples_on,
    write_raw,
    write_through,
)

from catalog.services.declaration import Declaration


#: Created after the backup, so the restored catalog must not know it.
LATE: Final = f"{RAW}$late"


class After(BaseModel):
    """What was written after the backup, and the estate read once it was."""

    model_config = ConfigDict(frozen=True)

    events_version: int
    #: The id under which the commit feed announced the insert into the events table. The restore discards that commit.
    events_announced: str
    daily_version: int
    late_uuid: str
    estate: Estate


def announced(pod: Pod, table: str, version: int) -> list[str]:
    """The ids under which the commit feed announces `table` at `version`, in feed order.

    A restore does not touch the stream, so it still holds the announcements of commits the restore discarded.
    """
    found: list[str] = []
    cursor = 0
    for _ in range(200):
        page = pod.admin.call("GET", "/management/v1/commit-events", params={"since": cursor})
        for entry in page["events"]:
            envelope = entry["event"]
            for output in envelope["data"].get("outputs") or []:
                if output["name"] == table and output.get("facets", {}).get("version", {}).get("datasetVersion") == str(version):
                    found.append(str(envelope["id"]))
        if not page["events"] and page["cursor"] == cursor:
            return found
        cursor = page["cursor"]
    raise DifferenceError([f"the commit feed did not settle after 200 pages for {table}"])


def after(dex: str, catalog: str, *, record: Seeded) -> After:
    """Make one write of every kind the restore must undo, and read each back.

    They are rows, a commit that names its run, a grant, an undrop, a drop and a new table.
    """
    pod = Pod(catalog, signed_in(dex))
    people = record.people
    inserted = write_through(pod, label="after", first=500, people=people, granted=DAILY)
    run = commit_run(pod, label="after", first=600, input_version=inserted.version, people=people)
    move_the_trash(pod)
    late_uuid = write_raw(pod.pipeline.namespace(), LATE, range(900, 902), author=people["pipeline"])
    estate = read_estate(pod, people=people, role=record.role)
    allowed = {(asked.table, asked.part): asked.allowed for asked in estate.asked}
    wrote = {
        "events version": (estate.tables[EVENTS].version, inserted.version),
        "derived table version": (estate.tables[DAILY].version, run.version),
        "carol's read on the derived table": (allowed[(DAILY, "grantee")], True),
        "tables listed in the raw namespace": (estate.listed[RAW], sorted(["events", "late", "restored"])),
        "trash": (sorted(str(entry["uuid"]) for entry in estate.trash), sorted([record.scratch_uuid, record.doomed_uuid])),
    }
    require([f"after: the {what} reads {got!r}, not {wanted!r}" for what, (got, wanted) in wrote.items() if got != wanted])
    ids = announced(pod, EVENTS, inserted.version)
    require([] if len(ids) == 1 else [f"after: the commit feed announces {EVENTS} v{inserted.version} {len(ids)} times, not once: {ids}"])
    return After(events_version=inserted.version, events_announced=ids[0], daily_version=run.version, late_uuid=late_uuid, estate=estate)


def late_is_unknown(pod: Pod) -> list[str]:
    """Nothing when the restored catalog does not know the table created after the backup, else a line saying it does."""
    try:
        described = pod.pipeline.namespace().describe_table(lance_namespace.DescribeTableRequest(id=id_of(LATE)))
    except lance_namespace.TableNotFoundError:
        return []
    return [f"after the restore, {LATE}, created after the backup, is described: {described.location}"]


def verify(dex: str, catalog: str, *, record: Seeded, written: After, declaration: Path) -> list[str]:
    """Check that the restored estate reads as the seed recorded it, then that it takes writes again.

    Returns:
        What was read, one line each, for the report.
    """
    pod = Pod(catalog, signed_in(dex))
    people = record.people
    estate = read_estate(pod, people=people, role=record.role)
    require([*differences(record.estate, estate, "after the restore"), *late_is_unknown(pod)])

    declared = Declaration.model_validate_json(declaration.read_text(encoding="utf-8")).tuples(root=ESTATE_ROOT, estate_warehouse=ESTATE_WAREHOUSE)
    held = {obj: tuples_on(pod.admin, obj) for obj in sorted({tup.object for tup in declared})}
    require(
        [
            f"the estate declaration's tuple is not held after the restore: {tup.user} {tup.relation} {tup.object}"
            for tup in declared
            if (tup.user, tup.relation) not in held[tup.object]
        ]
    )

    events_uuid = record.estate.tables[EVENTS].uuid
    inserted = write_through(pod, label="restored", first=700, people=people, granted=DAILY)
    require(read_the_write(pod, inserted, label="the restored catalog", people=people))
    # This insert takes the version number of the one the restore discarded, and the feed holds both. A follower acts on
    # each id once, so the two need different ids.
    ids = announced(pod, EVENTS, inserted.version)
    require(
        [
            *(
                [f"the restored catalog's insert is v{inserted.version}, not the discarded v{written.events_version}"]
                if inserted.version != written.events_version
                else []
            ),
            *(
                [f"the commit feed announces {EVENTS} v{inserted.version} as {ids}, not the discarded {written.events_announced} and one id more"]
                if len(ids) != 2 or ids[0] != written.events_announced or ids[1] == written.events_announced
                else []
            ),
        ]
    )
    run = commit_run(pod, label="restored", first=800, input_version=inserted.version, people=people)
    require(read_the_run(pod, run, label="the restored catalog", events_uuid=events_uuid))
    pod.admin.call("POST", f"/management/v1/table/{path(RESTORED)}/undrop", json={})
    undropped = table_state(pod.pipeline.namespace(), RESTORED)
    trash = pod.admin.call("GET", f"/management/v1/warehouses/{PROJECT}/trash")["objects"]
    require(
        [
            *([f"the undropped {RESTORED} answers uuid {undropped.uuid}, not {record.restored_uuid}"] if undropped.uuid != record.restored_uuid else []),
            *([f"the undropped {RESTORED} reads rows {undropped.ids}, not {record.restored_ids}"] if undropped.ids != record.restored_ids else []),
            *([f"the trash still lists {RESTORED} after its undrop: {trash}"] if any(entry["uuid"] == record.restored_uuid for entry in trash) else []),
        ]
    )
    return [
        f"the estate reads as backed up: {', '.join(f'{name} v{state.version} ({len(state.ids)} rows)' for name, state in estate.tables.items())}, "
        f"{len(estate.trash)} tables in the trash, {sum(len(holders) for holders in estate.grants.values())} holders",
        f"what was written after the backup is gone: {EVENTS} v{written.events_version}, {DAILY} v{written.daily_version}, carol's grant, "
        f"the undrop of {RESTORED}, the drop of {DOOMED}, {LATE} ({written.late_uuid})",
        f"{len(declared)} declared estate tuples held",
        f"the restored estate takes writes: {EVENTS} v{inserted.version}, carol's grant on {DAILY}, {DAILY} v{run.version} naming its run and input, "
        f"{RESTORED} undropped with its uuid and {len(undropped.ids)} rows",
        f"the commit feed announces {EVENTS} v{inserted.version} twice under two ids: the discarded commit's {ids[0]}, the restored catalog's {ids[1]}",
    ]


def audits(before: str, after_restore: str) -> list[str]:
    """Fail when maintenance's audit after the restore reports anything its audit before the backup did not.

    Returns:
        A line on each of the two audits, for the report.
    """
    was, now = audit_report(before), audit_report(after_restore)
    require(
        [
            f"the audit after the restore reports {what} the audit before the backup did not: {sorted(set(new) - set(old))}"
            for what, old, new in (
                ("findings", findings_of(was), findings_of(now)),
                ("unavailable categories", was.unavailable, now.unavailable),
                ("incomplete sources", was.incomplete, now.incomplete),
            )
            if not set(new) <= set(old)
        ]
    )
    return [
        f"{which}: {report.event} total={report.total} findings={report.findings}"
        for which, report in {"before the backup": was, "after the restore": now}.items()
    ]


def main(argv: Sequence[str] | None = None) -> int:
    """Run one phase; 0 when it found no difference, else 1."""
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    phases = parser.add_subparsers(dest="phase", required=True)
    writing = phases.add_parser("after")
    verifying = phases.add_parser("verify")
    for phase in (writing, verifying):
        phase.add_argument("--dex", required=True)
        phase.add_argument("--catalog", required=True)
        phase.add_argument("--record", type=Path, required=True)
        phase.add_argument("--after", type=Path, required=True)
    verifying.add_argument("--declaration", type=Path, required=True)
    auditing = phases.add_parser("audits")
    auditing.add_argument("--before", type=Path, required=True)
    auditing.add_argument("--after", type=Path, required=True)
    args = parser.parse_args(argv)
    try:
        match args.phase:
            case "after":
                record = Seeded.model_validate_json(args.record.read_text(encoding="utf-8"))
                written = after(args.dex, args.catalog, record=record)
                args.after.write_text(written.model_dump_json(indent=2), encoding="utf-8")
                said = [
                    f"written after the backup: {EVENTS} v{written.events_version}, {DAILY} v{written.daily_version} naming its run, carol's grant on {DAILY}, "
                    f"{RESTORED} undropped, {DOOMED} dropped, {LATE} created ({written.late_uuid})"
                ]
            case "verify":
                record = Seeded.model_validate_json(args.record.read_text(encoding="utf-8"))
                written = After.model_validate_json(args.after.read_text(encoding="utf-8"))
                said = verify(args.dex, args.catalog, record=record, written=written, declaration=args.declaration)
            case _:
                said = audits(args.before.read_text(encoding="utf-8"), args.after.read_text(encoding="utf-8"))
    except (DifferenceError, DoorError, ValueError) as failed:
        print(f"FAILED {args.phase}:\n{failed}", file=sys.stderr)
        return 1
    print("\n".join(f"{args.phase}: {line}" for line in said))
    return 0


if __name__ == "__main__":
    sys.exit(main())
