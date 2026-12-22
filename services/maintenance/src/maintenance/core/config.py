"""The settings of the maintenance service, read from `MAINTENANCE_*` and the estate's shared `RASK_*` variables.

There is no OpenFGA setting: a credential for it could write any tuple, so the catalog reads and changes the grants for
this service (`maintenance.services.credentials`).
"""

from functools import lru_cache
from typing import TYPE_CHECKING, Annotated, ClassVar, Final, Self

from pydantic import AfterValidator, Field, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

from lakehouse.events.bus import BusSettings
from lakehouse.events.openlineage import DEFAULT_DATASET_NAMESPACE, require_dataset_namespace
from lakehouse.events.signature_doors import SignatureDoorSettings
from lakehouse.governed.settings import ESTATE_WAREHOUSE
from lakehouse.lancekit.lance_session import affordable_cache_bytes, lance_session
from lakehouse.maintenance_doors import MAX_OBJECTS_PER_REQUEST
from lakehouse.storage.credential import S3KeyPair
from lakehouse.storage.objectfs import StoreTimeouts, lance_storage_options
from lakehouse.storage.options import StorageOptions
from lakehouse.storage.store_session import StoreIdentitySettings, env_alias, key_pair_in_force, require_one_store_identity


if TYPE_CHECKING:
    import lance


#: Maintenance's store client retries nothing: Lance re-issues a listing itself and its throttle retries a 429 or a 503,
#: and a pass that fails is tried again after `retry_seconds`.
_STORE_MAX_RETRIES: Final = 0
_STORE_RETRY_WINDOW_S: Final = 30


class MaintenanceStore(StoreIdentitySettings):
    """The buckets maintenance covers, and how it reaches the store."""

    s3_endpoint: str = Field(default="http://localhost:9000", alias="MAINTENANCE_S3_ENDPOINT")
    #: The bounds on each call to the store. Without them Lance waits over 300 s to open a dataset on a store that never
    #: answers, and a replica is held that long. The request bound leaves room for a large manifest from a slow store.
    store_connect_timeout_s: float = Field(default=2.0, gt=0, alias="MAINTENANCE_STORE_CONNECT_TIMEOUT_S")
    store_request_timeout_s: float = Field(default=30.0, gt=0, alias="MAINTENANCE_STORE_REQUEST_TIMEOUT_S")
    s3_bucket: str = Field(default="lance-catalog", alias="MAINTENANCE_S3_BUCKET")
    #: More buckets to maintain, comma-separated. The tables of a bucket named neither here nor by a warehouse record are
    #: never maintained, so their old versions pile up.
    s3_extra_buckets: str = Field(default="", alias="MAINTENANCE_S3_EXTRA_BUCKETS")
    #: Buckets the estate made for itself, comma-separated. They hold no governed table, so no warehouse record claims
    #: them, and unless named here the drift report counts each as an orphan every time.
    s3_platform_buckets: str = Field(default="", alias="MAINTENANCE_S3_PLATFORM_BUCKETS")

    @property
    def sweep_buckets(self) -> list[str]:
        """The primary bucket, then the extra ones, each once."""
        extras = [b.strip().removeprefix("s3://").strip("/") for b in self.s3_extra_buckets.split(",")]
        return list(dict.fromkeys([self.s3_bucket, *[b for b in extras if b]]))

    @property
    def platform_buckets(self) -> list[str]:
        """The buckets that need no warehouse record to claim them: the maintained ones and the platform's."""
        declared = [b.strip().removeprefix("s3://").strip("/") for b in self.s3_platform_buckets.split(",")]
        return list(dict.fromkeys([*self.sweep_buckets, *[b for b in declared if b]]))

    #: How many directories deep a bucket is walked to find datasets. A directory left unread at the limit makes the drift
    #: report incomplete, which stops the purge. Raising it lists more directories in every bucket.
    discovery_max_depth: int = Field(default=3, ge=1, le=16, alias="MAINTENANCE_DISCOVERY_MAX_DEPTH")
    #: The catalog's control root. Set it only where the catalog's `LANCE_CONTROL_ROOT` is set; both default to the
    #: primary bucket.
    control_root: str = Field(default="", alias="MAINTENANCE_CONTROL_ROOT")
    #: The external blob bases the catalog approves, each with the warehouses it is approved for, as a JSON object. It must
    #: hold what the catalog's own setting holds: a base missing here is reported as a finding on every table that uses it.
    external_blob_bases: dict[str, list[str]] = Field(default_factory=dict, validation_alias="LANCE_EXTERNAL_BLOB_BASES")
    #: The id of the estate's own warehouse. It has no registry record, so a table under it is maintained when its bucket
    #: is one of `sweep_buckets`.
    estate_warehouse: ClassVar[str] = ESTATE_WAREHOUSE

    @property
    def external_blob_base_list(self) -> list[str]:
        """The configured external blob bases, whichever warehouse each is approved for."""
        return [base.strip() for base in self.external_blob_bases if base.strip()]

    @property
    def resolved_control_root(self) -> str:
        """The catalog's control root, by default the primary bucket."""
        return self.control_root or f"s3://{self.s3_bucket}"

    @model_validator(mode="after")
    def _one_store_identity(self) -> Self:
        """Refuse a key pair beside the token, and a token sent to the public AWS STS."""
        require_one_store_identity(self.web_identity, env_pair=self.env_pair, prefix="MAINTENANCE")
        return self

    def s3_key_pair(self) -> S3KeyPair:
        """The key pair maintenance's own reads and records sign with.

        Raises:
            StoreCredentialUnavailableError: The service signs with its token's session and holds none that is unexpired (503).
        """
        return key_pair_in_force(self.web_identity, self.env_pair)

    @property
    def store_timeouts(self) -> StoreTimeouts:
        """The bounds on each of maintenance's store calls, under its own session and under a vended one alike."""
        return StoreTimeouts(
            connect_s=self.store_connect_timeout_s,
            request_s=self.store_request_timeout_s,
            max_retries=_STORE_MAX_RETRIES,
            retry_window_s=_STORE_RETRY_WINDOW_S,
        )

    def storage_options(self) -> StorageOptions:
        """Lance's `storage_options` for the endpoint, under the key pair in force and `store_timeouts`."""
        return lance_storage_options(self.s3_endpoint, self.s3_key_pair(), self.s3_region).with_options(self.store_timeouts.storage_options())


class MaintenanceCatalogDoor(BaseSettings):
    """Where the catalog is, and who maintenance asks it as."""

    #: The catalog, whose credential door is the only source of a write credential: `maintain` tier, one table, expiring.
    #: While it is unset, or the catalog vends no credentials, every pass that would write is refused.
    catalog_url: str = Field(default="", alias="MAINTENANCE_CATALOG_URL")
    #: The subject this service acts as in the events it signs and the refusals it reports. The catalog takes the caller
    #: from the verified service-account token, so this must be this pod's own subject
    #: (`kubernetes~system:serviceaccount:<namespace>:<name>`), or the two name different principals.
    catalog_service_identity: str = Field(default="kubernetes~system:serviceaccount:default:rask-sa-maintenance", alias="MAINTENANCE_CATALOG_SERVICE_IDENTITY")
    #: This pod's projected service-account token for the catalog. Read it on every call: the kubelet rotates it.
    catalog_identity_token_file: str = Field(default="/var/run/secrets/rask/identity/rask-catalog/token", alias="RASK_CATALOG_IDENTITY_TOKEN_FILE")
    #: The catalog's own request deadline, in seconds; no write of a catalog request outlives it. The grant census waits
    #: this long for its answer, and the drift report leaves alone a bucket younger than this, whose warehouse may still be
    #: being created.
    catalog_request_deadline_s: float = Field(default=300.0, gt=0, alias="MAINTENANCE_CATALOG_REQUEST_DEADLINE_S")


#: The name maintenance's connections report to the database server.
DATABASE_APPLICATION_NAME: Final = "rask-maintenance"

_HOUR_SECONDS: Final = 3600
#: The seconds between two firings of each alias a NATS message schedule takes.
_ALIAS_PERIOD_SECONDS: Final = frozendict(
    {
        "@hourly": _HOUR_SECONDS,
        "@daily": 24 * _HOUR_SECONDS,
        "@weekly": 7 * 24 * _HOUR_SECONDS,
        "@monthly": 30 * 24 * _HOUR_SECONDS,
        "@yearly": 365 * 24 * _HOUR_SECONDS,
    }
)


class MaintenanceQueue(BaseSettings):
    """The work queue on NATS JetStream: how the worker reaches it, and how a task is bounded, retried and scheduled.

    The chart creates the streams and their durable consumers. The worker creates nothing.
    """

    #: The bus the worker connects to. Empty runs no worker.
    nats_url: str = Field(default="", alias="MAINTENANCE_NATS_URL")
    #: How often a running task tells JetStream it is still being worked on. Keep it well under `task_ack_wait_seconds`, or
    #: a long pass is handed to a second replica while the first still runs it.
    task_heartbeat_seconds: float = Field(default=20.0, gt=0, alias="MAINTENANCE_TASK_HEARTBEAT_SECONDS")
    #: How long JetStream waits for a heartbeat before it hands a task to another replica; it must equal the consumer's ack
    #: wait. A worker whose heartbeats go unanswered this long ends itself, since its task may then be another's.
    task_ack_wait_seconds: float = Field(default=60.0, gt=0, alias="MAINTENANCE_TASK_ACK_WAIT_SECONDS")
    #: Deliveries of one task before the worker ends it and counts it. The consumer allows one more, so that a task which
    #: outlived its worker every time is ended without running.
    task_max_deliver: int = Field(default=10, ge=1, alias="MAINTENANCE_TASK_MAX_DELIVER")
    #: A pass running longer than this is logged and counted once, and keeps its task. At twice this its replica ends its
    #: own process.
    max_pass_seconds: int = Field(default=1800, ge=60, alias="MAINTENANCE_MAX_PASS_SECONDS")
    #: The longest a table goes without a pass. It bounds the delay for what no event announces, such as a lost commit event
    #: or the versions a deleted tag or branch releases.
    recheck_hours: int = Field(default=24, ge=1, alias="MAINTENANCE_RECHECK_HOURS")
    #: When a pass that could not decide, or found the table's history held, is tried again.
    retry_seconds: int = Field(default=900, ge=60, alias="MAINTENANCE_RETRY_SECONDS")
    #: How long after the first commit of a burst its table's pass runs. That pass covers every commit made before it, so
    #: commits cause at most one pass per delay.
    commit_pass_delay_seconds: int = Field(default=300, ge=1, alias="MAINTENANCE_COMMIT_PASS_DELAY_SECONDS")
    #: How long a stopping replica lets its running task finish. Keep it under the pod's `terminationGracePeriodSeconds`. A
    #: task cut short goes to another replica.
    drain_seconds: float = Field(default=50.0, gt=0, alias="MAINTENANCE_DRAIN_SECONDS")
    #: The port the kubelet probes the worker on.
    worker_port: int = Field(default=8001, ge=1, le=65535, alias="MAINTENANCE_WORKER_PORT")
    #: While the lakehouse is read-only the worker takes no task. Each stays queued and spends no delivery.
    read_only: bool = Field(default=False, alias="MAINTENANCE_READ_ONLY")
    #: When the audit runs, as a NATS message schedule, once per firing whatever the replica count: the drift report
    #: without the storage walk, its repairs, the release of overdue drops, and the return of lost tasks.
    audit_schedule: str = Field(default="@hourly", alias="MAINTENANCE_AUDIT_SCHEDULE")
    #: When the scan runs: the audit with the storage walk, then the purge. A cron here has six fields, seconds first;
    #: nats-server 2.15 refuses five. It is at half past so that it does not wait for the hourly audit, since the two
    #: never run at once.
    scan_schedule: str = Field(default="0 30 0 * * *", alias="MAINTENANCE_SCAN_SCHEDULE")

    #: The bound of an orphan check, of the audit and of the scan, each in the place of `max_pass_seconds`. The audit's
    #: stays under the hour between two audits, which never overlap. The scan's storage walk makes three requests per table,
    #: so too low a bound ends it on every delivery and it waits for the next day.
    orphan_check_max_seconds: int = Field(default=1800, ge=60, alias="MAINTENANCE_ORPHAN_CHECK_MAX_SECONDS")
    audit_max_seconds: int = Field(default=1800, ge=60, alias="MAINTENANCE_AUDIT_MAX_SECONDS")
    scan_max_seconds: int = Field(default=7200, ge=60, alias="MAINTENANCE_SCAN_MAX_SECONDS")

    @property
    def audit_period_seconds(self) -> int:
        """The length of one window of `audit_schedule`, in which a capped step of the audit takes one share.

        An alias has its own period, a month being 30 days and a year 365. A cron expression counts as an hour.
        """
        return _ALIAS_PERIOD_SECONDS.get(self.audit_schedule, _HOUR_SECONDS)

    @property
    def max_seconds_by_kind(self) -> dict[str, float]:
        """The bound of each task kind that has its own. `max_pass_seconds` bounds the others."""
        return {"orphans": self.orphan_check_max_seconds, "audit": self.audit_max_seconds, "scan": self.scan_max_seconds}

    @model_validator(mode="after")
    def _a_bus_needs_the_pods_token(self) -> Self:
        """Refuse a bus address without the token the worker proves itself with there."""
        if self.nats_url and not BusSettings().token_file:
            raise ValueError("MAINTENANCE_NATS_URL needs the pod's token for the bus (RASK_BUS_TOKEN_FILE): the worker presents nothing else there")
        return self


class MaintenanceSettings(SignatureDoorSettings, MaintenanceStore, MaintenanceCatalogDoor, MaintenanceQueue, BaseSettings):
    """Every setting of the maintenance service."""

    # `validate_by_name` makes the environment source look a field up by its bare name too, so a field `address` would take
    # whatever `$ADDRESS` holds. `env_prefix` moves that second lookup under `MAINTENANCE_`.
    model_config = SettingsConfigDict(
        validate_by_name=True, validate_by_alias=True, env_prefix="MAINTENANCE_", alias_generator=env_alias("MAINTENANCE"), extra="ignore"
    )

    #: The two cache limits of the shared Lance session, in MiB. `shared_lance_session` lowers them to what the container
    #: can hold. Lance's own defaults are 1 GiB and 6 GiB for each open.
    lance_metadata_cache_mb: int = Field(default=128, ge=8, alias="MAINTENANCE_LANCE_METADATA_CACHE_MB")
    lance_index_cache_mb: int = Field(default=256, ge=8, alias="MAINTENANCE_LANCE_INDEX_CACHE_MB")

    #: Whether the service writes the `lance.audit` trail. It is evidence, so it is on unless a deployment turns it off.
    audit_enabled: bool = Field(default=True, alias="RASK_AUDIT_ENABLED")
    #: How old a version must be before it may expire, on a table no policy governs.
    older_than_days: int = Field(default=7, ge=1, alias="MAINTENANCE_OLDER_THAN_DAYS")
    #: How long a credential the catalog vends lives; 0 where it vends none. No pass removes a version replaced more
    #: recently than this, whatever the policy says, because a reader may still hold it.
    vended_credential_seconds: int = Field(default=0, ge=0, alias="MAINTENANCE_VENDED_CREDENTIAL_SECONDS")

    #: Whether a write announced on `lineage_topic` by a signed producer schedules a pass of its table
    #: (`maintenance.services.arrival`). Off, a table waits for its next recheck. The chart declares the consumer it needs.
    arrival_enabled: bool = Field(default=False, alias="MAINTENANCE_ARRIVAL_ENABLED")
    #: The fewest reclaimable versions, by Lance's own count, for which a pass expires any. Each expiry costs a vended
    #: credential, a commit and a listing.
    min_versions_to_expire: int = Field(default=20, ge=1, alias="MAINTENANCE_MIN_VERSIONS_TO_EXPIRE")

    #: Whether each expiry is recorded as a signed lineage run, published by the catalog's relay. An event that cannot be
    #: recorded is counted and never fails a pass.
    lineage_emit_enabled: bool = Field(default=False, alias="MAINTENANCE_LINEAGE_EMIT_ENABLED")
    #: The topic the catalog announces commits on.
    lineage_topic: str = Field(default="lineage.events.v1", alias="RASK_LINEAGE_TOPIC")
    #: Every table's OpenLineage dataset namespace. It must equal the catalog's `LANCE_LINEAGE_DATASET_NAMESPACE`, or the
    #: two services' events name different datasets.
    lineage_dataset_namespace: Annotated[str, AfterValidator(require_dataset_namespace)] = Field(
        default=DEFAULT_DATASET_NAMESPACE, alias="MAINTENANCE_LINEAGE_DATASET_NAMESPACE"
    )

    #: Whether the daily scan deletes the bytes of dropped tables past their deadline. It does so only when the drift report
    #: of the same scan is clean (`purge.report_is_clean`), so an estate that keeps drifting reclaims nothing. The bytes of a
    #: drop that asked for deletion are purged by the table's own task, whatever this says.
    trash_purge_enabled: bool = Field(default=False, alias="MAINTENANCE_TRASH_PURGE_ENABLED")
    #: The most records one scan purges, oldest first. The rest are reported and left for later scans.
    trash_purge_max_per_tick: int = Field(default=25, ge=1, le=1000, alias="MAINTENANCE_TRASH_PURGE_MAX_PER_TICK")
    #: Report what the purge would delete, and delete nothing. It wins over `trash_purge_enabled`. The plan is an upper
    #: bound: the catalog's refusal, a location that is no dataset and a failing delete show only in a real run.
    trash_purge_dry_run: bool = Field(default=False, alias="MAINTENANCE_TRASH_PURGE_DRY_RUN")

    #: How old a transaction or deletion file that no retained version references must be before the orphan check deletes it.
    #: Lance's cleanup skips those written after its earliest retained manifest. Only age tells an abandoned file from one
    #: still being written, so the default is Lance's own seven days for an unverified file. Under an hour, the longest a
    #: commit may hold a file it has not committed, live files are deleted; the chart refuses less.
    unreferenced_grace_seconds: int = Field(default=7 * 24 * 3600, ge=0, alias="MAINTENANCE_UNREFERENCED_GRACE_SECONDS")

    #: Whether each table gets an orphan check, which deletes the files above. Off, none is scheduled, and one already
    #: scheduled ends when it fires.
    orphan_check_enabled: bool = Field(default=True, alias="MAINTENANCE_ORPHAN_CHECK_ENABLED")
    #: Whether the store is set up to send an event for each object written to a governed bucket. If so, the audit reports
    #: every governed bucket without that rule.
    store_events_expected: bool = Field(default=False, alias="MAINTENANCE_STORE_EVENTS_EXPECTED")
    #: The longest time between two orphan checks of a table, in days. The interval starts at a day and doubles while the
    #: table is clean. A table the check cannot judge, such as one with a branch, waits this long.
    orphan_check_ceiling_days: int = Field(default=30, ge=1, alias="MAINTENANCE_ORPHAN_CHECK_CEILING_DAYS")

    #: Whether the audit has the catalog write back lost tuples between warehouses and projects
    #: (`maintenance.services.rebuild`). It deletes no tuple. With the dry run on, it only reports what it would write.
    tuple_rebuild_enabled: bool = Field(default=False, alias="MAINTENANCE_TUPLE_REBUILD_ENABLED")
    tuple_rebuild_dry_run: bool = Field(default=True, alias="MAINTENANCE_TUPLE_REBUILD_DRY_RUN")
    #: The most objects one audit names to the catalog, which refuses a longer list whole. The rest are reported and left for
    #: later audits. The same holds for `drift_repair_max_per_tick`.
    tuple_rebuild_max_per_tick: int = Field(default=50, ge=1, le=MAX_OBJECTS_PER_REQUEST, alias="MAINTENANCE_TUPLE_REBUILD_MAX_PER_TICK")

    #: Whether the audit has the catalog revoke the grants of objects that no longer exist and write back the lost link of a
    #: table or namespace to its container (`maintenance.services.repair`). With the dry run on, it only reports what it would
    #: do. The cap counts both.
    drift_repair_enabled: bool = Field(default=False, alias="MAINTENANCE_DRIFT_REPAIR_ENABLED")
    drift_repair_dry_run: bool = Field(default=True, alias="MAINTENANCE_DRIFT_REPAIR_DRY_RUN")
    drift_repair_max_per_tick: int = Field(default=50, ge=1, le=MAX_OBJECTS_PER_REQUEST, alias="MAINTENANCE_DRIFT_REPAIR_MAX_PER_TICK")

    #: Whether the audit ends the trash records of deleted warehouses once their bytes are proven gone
    #: (`maintenance.services.tombstones`). It deletes no bytes. With the dry run on, it only reports what it would end.
    tombstone_sweep_enabled: bool = Field(default=False, alias="MAINTENANCE_TOMBSTONE_SWEEP_ENABLED")
    tombstone_sweep_dry_run: bool = Field(default=True, alias="MAINTENANCE_TOMBSTONE_SWEEP_DRY_RUN")
    #: The most records one audit judges. Each costs a listing of the store.
    tombstone_sweep_max_per_tick: int = Field(default=50, ge=1, le=5000, alias="MAINTENANCE_TOMBSTONE_SWEEP_MAX_PER_TICK")

    #: The most drops past their deadline one audit asks the catalog to release, one request each. A drop's own task
    #: releases it at its deadline, so the audit meets only those no task released.
    trash_release_max_per_tick: int = Field(default=200, ge=1, le=5000, alias="MAINTENANCE_TRASH_RELEASE_MAX_PER_TICK")

    #: Whether each purge is announced as a signed control event, published by the catalog's relay. An event that cannot be
    #: recorded is logged and counted, and never fails a purge.
    control_emit_enabled: bool = Field(default=False, alias="MAINTENANCE_CONTROL_EMIT_ENABLED")

    #: The identity this service signs its events as, and names as their author. It selects the private key in the secret
    #: store. Empty, the service signs nothing.
    signing_identity: str = Field(default="", alias="RASK_SIGNING_IDENTITY")


def shared_lance_session() -> lance.Session:
    """The process's one Lance session, its caches limited to what the container can hold.

    Lance treats the limits as soft, so the configured sizes are lowered to a share of the container's memory. A version
    whose data files were deleted can still be answered from the cache (`lakehouse.lancekit.lance_session`).
    """
    settings = get_settings()
    metadata, index = affordable_cache_bytes(settings.lance_metadata_cache_mb << 20, settings.lance_index_cache_mb << 20)
    return lance_session(metadata, index)


@lru_cache
def get_settings() -> MaintenanceSettings:
    """The process's settings, read once from the environment."""
    return MaintenanceSettings()
