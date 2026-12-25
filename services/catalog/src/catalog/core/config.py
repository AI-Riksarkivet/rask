"""The catalog's settings, read from the environment, and the options it opens the object store and Lance with.

The catalog's own variables start with `LANCE_`, and those it shares with other services with `RASK_`. A combination that
could not work is refused when the settings are read.
"""

import re
from datetime import timedelta
from functools import lru_cache
from typing import TYPE_CHECKING, Annotated, Final, Literal, Self

from pydantic import AfterValidator, Field, field_validator, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

from lakehouse.database import DatabaseSettings
from lakehouse.events.bus import BusSettings
from lakehouse.events.openlineage import DEFAULT_DATASET_NAMESPACE, require_dataset_namespace
from lakehouse.events.signature_doors import SignatureDoorSettings
from lakehouse.governed.principal import PrincipalKey
from lakehouse.governed.settings import GovernedAuthSettings
from lakehouse.storage.credential import S3KeyPair
from lakehouse.storage.objectfs import SSE_KMS_ALGORITHMS, StoreTimeouts, lance_storage_options
from lakehouse.storage.options import StorageOptions, on_s3
from lakehouse.storage.store_session import SessionSeconds, StoreIdentitySettings, env_alias, key_pair_in_force, require_one_store_identity
from lakehouse.storage.uri import split_s3_uri


if TYPE_CHECKING:
    # `lance` is slow to import, and every catalog process imports this module.
    import lance


_STORAGE_PREFIX = "storage."

#: The name the catalog's database sessions carry, which tells them apart from other services' sessions.
DATABASE_APPLICATION_NAME: Final = "rask-catalog"

#: Threads of one process that may wait for a commit turn at once; more are refused. A waiter holds a request thread, so
#: these and the writes admitted at once must stay below `request_threads`, or reads would wait behind them.
COMMIT_TURN_THREAD_WAITERS: Final = 4

#: The ARN of a KMS key. A session policy can name a key only by its key ARN: an alias or a bare id grants nothing.
_KMS_KEY_ARN: Final = re.compile(r"arn:aws(?:-[a-z]+)*:kms:[a-z0-9-]+:\d{12}:key/[A-Za-z0-9-]+")

#: `metadata` for describing and listing, `data` for moving rows. Each has its own timeouts (`CatalogReadBounds`).
StorePlane = Literal["metadata", "data"]

#: None, because Lance itself tries a failed listing six times per open (pylance 12.0.0), and each retry here would
#: multiply that.
_METADATA_MAX_RETRIES: Final = 0
_METADATA_RETRY_WINDOW_S: Final = 5
#: Retrying one part of a long transfer saves the whole of it.
_DATA_MAX_RETRIES: Final = 3
_DATA_RETRY_WINDOW_S: Final = 300


class LanceSessionCaps(BaseSettings):
    """The two Lance cache ceilings, readable without the store credentials `Settings` requires."""

    model_config = SettingsConfigDict(validate_by_name=True, validate_by_alias=True, env_prefix="LANCE_", extra="ignore")

    #: MiB of each cache, lowered to what the container's memory limit affords. Lance's own defaults, 1 GiB for metadata
    #: and 6 GiB for indexes, are more than a catalog pod has.
    lance_metadata_cache_mb: int = Field(default=128, ge=8, alias="LANCE_METADATA_CACHE_MB")
    lance_index_cache_mb: int = Field(default=256, ge=8, alias="LANCE_INDEX_CACHE_MB")


class CatalogStorageSettings(StoreIdentitySettings):
    """The object store this catalog reads and writes through."""

    #: Its scheme alone decides whether plain HTTP is allowed, so that a TLS endpoint can never fall back to it.
    s3_endpoint: str = Field(default="http://rask-rustfs:9000", alias="LANCE_S3_ENDPOINT")
    #: Address a bucket as a host name (`bucket.host`) and not as a path (`host/bucket`).
    s3_virtual_hosted: bool = Field(default=False, alias="LANCE_S3_VIRTUAL_HOSTED")
    #: Encryption at rest, passed on with every vended credential, because a client that has one writes to the store
    #: without the catalog. Unset, the bucket's own setting decides.
    s3_server_side_encryption: str | None = Field(default=None, alias="LANCE_S3_SERVER_SIDE_ENCRYPTION")
    s3_sse_kms_key_id: str | None = Field(default=None, alias="LANCE_S3_SSE_KMS_KEY_ID")
    s3_sse_bucket_key_enabled: bool | None = Field(default=None, alias="LANCE_S3_SSE_BUCKET_KEY_ENABLED")
    #: The store's address given to clients with a vended credential, which pylance uses over the client's own. Set it when
    #: `s3_endpoint` resolves only inside the cluster, or no client outside can write. Unset, `s3_endpoint` is given.
    s3_vended_endpoint: str | None = Field(default=None, alias="LANCE_S3_VENDED_ENDPOINT")

    @property
    def vended_store_endpoint(self) -> str:
        """The store's address for clients: `s3_vended_endpoint`, else the catalog's own."""
        return self.s3_vended_endpoint or self.s3_endpoint


class CatalogReadBounds(BaseSettings):
    """How long one call to the object store may take, and how large one query's answer may be."""

    model_config = SettingsConfigDict(validate_by_name=True, validate_by_alias=True, env_prefix="LANCE_", extra="ignore")

    #: Seconds to connect to the store, for every call.
    store_connect_timeout_s: float = Field(default=2.0, gt=0, alias="LANCE_STORE_CONNECT_TIMEOUT_S")
    #: Seconds for one whole request that describes or lists, its body included. Lance repeats a failed one, so with these
    #: defaults opening a table on a store that never answers fails after about 33 seconds.
    store_request_timeout_s: float = Field(default=5.0, gt=0, alias="LANCE_STORE_REQUEST_TIMEOUT_S")
    #: Seconds for one whole request that moves rows. It must allow for a 5 MiB part on the slowest link, or a large write
    #: is cut off.
    data_store_request_timeout_s: float = Field(default=120.0, gt=0, alias="LANCE_DATA_STORE_REQUEST_TIMEOUT_S")
    #: MiB of the largest `/query` answer. The whole answer is held in memory before it is sent, so a query's row limit is
    #: capped, by the width of its columns, to stay within this.
    query_max_response_mb: int = Field(default=16, ge=1, alias="LANCE_QUERY_MAX_RESPONSE_MB")

    @property
    def store_timeouts(self) -> StoreTimeouts:
        return StoreTimeouts(
            connect_s=self.store_connect_timeout_s,
            request_s=self.store_request_timeout_s,
            max_retries=_METADATA_MAX_RETRIES,
            retry_window_s=_METADATA_RETRY_WINDOW_S,
        )

    @property
    def data_store_timeouts(self) -> StoreTimeouts:
        return StoreTimeouts(
            connect_s=self.store_connect_timeout_s,
            request_s=self.data_store_request_timeout_s,
            max_retries=_DATA_MAX_RETRIES,
            retry_window_s=_DATA_RETRY_WINDOW_S,
        )


class CatalogStore(CatalogStorageSettings, CatalogReadBounds):
    """Where the catalog keeps its tables, and the options for reaching them with the current credential."""

    root: str = Field(default="s3://lance-catalog", alias="LANCE_REST_ROOT")
    control_root: str = Field(default="", alias="LANCE_CONTROL_ROOT")

    @property
    def registry_root(self) -> str:
        """The control root, which is `root` unless `LANCE_CONTROL_ROOT` is set."""
        return self.control_root or self.root

    def s3_key_pair(self) -> S3KeyPair:
        """The credential for the store now: the session the catalog's token was exchanged for, or the environment's pair.

        Raises:
            StoreCredentialUnavailableError: There is no unexpired session.
        """
        return key_pair_in_force(self.web_identity, self.env_pair)

    def namespace_properties(self, *, root: str | None = None, plane: StorePlane = "metadata") -> dict[str, str]:
        """The properties for `lance_namespace.connect`, for the catalog's root or a warehouse's `root`.

        They hold the credential in clear, and it expires, so build them for each connection and never keep or log them.
        Security: the endpoint cannot be chosen, because these carry the catalog's own credential, which no other store may
        be sent.

        Raises:
            StoreCredentialUnavailableError: There is no unexpired session.
        """
        return {
            "root": root or self.root,
            # Indexes on `__manifest` cost more than they save at this size: without them it is one file, read in one GET
            # (pylance 13.0.0, up to 1,000 objects).
            "inline_optimization_enabled": "false",
            # Security: when on, the backend also serves every `<name>.lance` directory at the root as a table, though the
            # catalog has no record or grant for it.
            "dir_listing_enabled": "false",
            **{f"{_STORAGE_PREFIX}{key}": value for key, value in self.storage_options(plane=plane).in_clear().items()},
        }

    def timeouts_for(self, plane: StorePlane) -> StoreTimeouts:
        """The timeouts and retries of `plane`."""
        return self.store_timeouts if plane == "metadata" else self.data_store_timeouts

    def storage_options(self, *, plane: StorePlane = "metadata") -> StorageOptions:
        """The object store options for opening a dataset, with the current credential and the timeouts of `plane`.

        Raises:
            StoreCredentialUnavailableError: There is no unexpired session.
        """
        options = lance_storage_options(self.s3_endpoint, self.s3_key_pair(), self.s3_region, virtual_hosted=self.s3_virtual_hosted)
        return options.with_options(self.timeouts_for(plane).storage_options())


class CatalogControlBusSettings(BaseSettings):
    """The control events, the relay of events not sent yet, and the commit feed."""

    #: Whether each change of governance or metadata is published on `catalog.control.v1`.
    control_emit_enabled: bool = Field(default=False, alias="LANCE_CONTROL_EMIT_ENABLED")
    #: Pages of the commit feed one replica serves at once; more are answered 429. Each page checks up to 50 tables with
    #: OpenFGA, which slows the checks of every other request.
    commit_feed_max_concurrent_pages: int = Field(default=2, ge=1, alias="LANCE_COMMIT_FEED_MAX_CONCURRENT_PAGES")
    #: Messages of the commit topic one replica remembers having verified. Below the number the stream holds, followers
    #: make it check the same signatures again.
    commit_feed_verdicts_kept: int = Field(default=10_000, ge=1, alias="LANCE_COMMIT_FEED_VERDICTS_KEPT")
    #: Seconds between two runs of the relay, which sends the events that a stopped request or an outage of the bus left
    #: unsent. It must be positive: without the relay they are never sent, and what they are about can never be purged.
    events_relay_period_seconds: float = Field(default=10, alias="LANCE_EVENTS_RELAY_PERIOD_SECONDS")
    #: Days the row of a sent event is kept.
    events_sent_retention_days: float = Field(default=7, gt=0, alias="LANCE_EVENTS_SENT_RETENTION_DAYS")


class CatalogLineageSettings(BaseSettings):
    """How each write to a table is announced, and which accounts are this release's own."""

    #: Whether each write to a table is announced as an OpenLineage event.
    lineage_emit_enabled: bool = Field(default=False, alias="LANCE_LINEAGE_EMIT_ENABLED")
    #: The topic of those events. A breaking change of their schema needs a new `.vN`.
    lineage_topic: str = Field(default="lineage.events.v1", alias="RASK_LINEAGE_TOPIC")
    #: The OpenLineage namespace of every table, `lance-namespace://<host><prefix>` with this catalog's public address. Two
    #: catalogs with the same value would have their tables taken for one another by whoever reads the events of both.
    lineage_dataset_namespace: Annotated[str, AfterValidator(require_dataset_namespace)] = Field(
        default=DEFAULT_DATASET_NAMESPACE, alias="LANCE_LINEAGE_DATASET_NAMESPACE"
    )
    #: The service accounts of this release, as full principals. When the configuration stops naming a grant, the catalog
    #: revokes it only from one of these, so grants an administrator made to other accounts stay. Empty revokes none.
    own_accounts: list[PrincipalKey] = Field(default_factory=list, alias="LANCE_OWN_ACCOUNTS")


class CatalogMaintenanceSettings(BaseSettings):
    """The catalog's own timers and what they reclaim, release and announce. A period of 0 turns a timer off."""

    #: Refuse every `/v1` request that changes something with 503, for the time of a migration.
    maintenance_read_only: bool = Field(default=False, alias="LANCE_MAINTENANCE_READ_ONLY")
    #: Days between the notice of an erasure and the release of the tags and branches that keep the erased rows (ADR 0138).
    #: A scheduled release cannot be cancelled or extended.
    erasure_release_grace_days: int = Field(default=7, ge=0, alias="LANCE_ERASURE_RELEASE_GRACE_DAYS")
    #: Days until an erasure is due. GDPR Art. 12(3) allows one month. A later one is only shown as overdue.
    erasure_deadline_days: int = Field(default=30, ge=1, alias="LANCE_ERASURE_DEADLINE_DAYS")
    #: Seconds between two runs of the timer that performs due releases. At 0 a scheduled release never happens.
    erasure_release_period_seconds: float = Field(default=0, ge=0, alias="LANCE_ERASURE_RELEASE_PERIOD_SECONDS")
    #: Seconds between two runs of the timer that announces commits whose announcement was lost, on the tables written
    #: through the catalog. At 0 they are never announced.
    commit_reconcile_period_seconds: float = Field(default=0, ge=0, alias="LANCE_COMMIT_RECONCILE_PERIOD_SECONDS")
    #: Whether deleting a branch only hides it when the warehouse keeps dropped tables. The hiding relies on Lance
    #: behaviour that its format does not promise. Off, a delete is final, and branches already hidden can still be
    #: restored until their deadline.
    branch_trash_enabled: bool = Field(default=True, alias="LANCE_BRANCH_TRASH_ENABLED")
    #: Seconds between two runs of the timer that deletes hidden branches past their deadline. At 0 their files stay.
    branch_trash_period_seconds: float = Field(default=0, ge=0, alias="LANCE_BRANCH_TRASH_PERIOD_SECONDS")
    #: Seconds between two walks of every table for commits that were made without the catalog.
    commit_walk_period_seconds: float = Field(default=0, ge=0, alias="LANCE_COMMIT_WALK_PERIOD_SECONDS")
    #: Seconds a commit may be unannounced before it counts as lost. Keep it above the time the relay needs to send an event,
    #: or an announcement still on its way is taken for a lost one.
    commit_reconcile_grace_seconds: int = Field(default=600, ge=0, alias="LANCE_COMMIT_RECONCILE_GRACE_SECONDS")
    #: Seconds after which a commit is no longer looked for. Keep it below the age at which the commit topic's stream
    #: deletes messages.
    commit_reconcile_horizon_seconds: int = Field(default=86400, ge=1, alias="LANCE_COMMIT_RECONCILE_HORIZON_SECONDS")
    #: Seconds between two runs of the timer that removes old versions of each root's `__manifest`. At 0 all are kept.
    manifest_reclaim_period_seconds: float = Field(default=0, ge=0, alias="LANCE_MANIFEST_RECLAIM_PERIOD_SECONDS")
    #: Seconds a version of `__manifest` is kept, and so how long a dropped name can still be read in its history.
    manifest_retain_seconds: int = Field(default=3600, ge=0, alias="LANCE_MANIFEST_RETAIN_SECONDS")

    @property
    def connection_max_age_seconds(self) -> float:
        """Seconds the catalog uses one namespace connection before it builds a new one.

        It must stay well below `manifest_retain_seconds`. A connection finds new versions of `__manifest` by looking only
        for the one after its own (Lance 13.0.0), so once that one is removed every call on the connection fails. The
        factor of four allows for clocks that disagree.
        """
        return self.manifest_retain_seconds / 4

    #: Days the maintenance service keeps an old version by default. The catalog only reports it, so it must equal what that
    #: service is configured with.
    erasure_cleanup_window_days: int = Field(default=7, ge=0, alias="LANCE_ERASURE_CLEANUP_WINDOW_DAYS")


class CatalogDeclarationSettings(BaseSettings):
    """The file that declares the estate's own grants, and how often they are applied."""

    #: The file with the estate's administrators and the roles of the release's services. Empty declares nothing.
    declaration_file: str = Field(default="", alias="LANCE_DECLARATION_FILE")
    #: Seconds between two runs of the timer that makes the grants match the file. At 0 the file is never applied.
    declaration_converge_period_seconds: float = Field(default=0, ge=0, alias="LANCE_DECLARATION_CONVERGE_PERIOD_SECONDS")


class CatalogVendingSettings(BaseSettings):
    """Credential vending: which mode, and how long a vended credential lives."""

    #: `mode_b` gives out no credential. `web_identity` gives a client a session of the store that is limited to one table
    #: and to reading or writing, exchanged for the catalog's own token, which `LANCE_S3_WEB_IDENTITY_TOKEN_FILE` must name.
    vending_mode: Literal["mode_b", "web_identity"] = Field(default="mode_b", alias="LANCE_VENDING_MODE")
    #: Seconds a vended credential is valid.
    vending_ttl_seconds: SessionSeconds = Field(default=900, alias="LANCE_VENDING_TTL_SECONDS")

    @property
    def vended_credential_lifetime(self) -> timedelta:
        """How long a vended credential can read, or zero when none are vended.

        A replaced version must be kept at least this long, or a client reading it loses its files.
        """
        return timedelta(seconds=self.vending_ttl_seconds) if self.vending_mode == "web_identity" else timedelta(0)


class CatalogAuthzSettings(BaseSettings):
    """The identity the catalog signs its events as, and the identities that may maintain tables."""

    #: The subject the catalog signs its events as, its own service account's. Its private key is read from the secret store
    #: that `RASK_SECRET_STORE_ADDR` names. Empty, events are sent unsigned.
    signing_identity: str = Field(default="", alias="RASK_SIGNING_IDENTITY")
    #: The principals that may compact, index and clean up tables, without a right to write data. Each gets `maintenance` on
    #: every warehouse, which reaches all tables in it. A bare name is refused.
    fga_maintainers: list[PrincipalKey] = Field(default_factory=list, alias="LANCE_FGA_MAINTAINERS")


class Settings(
    GovernedAuthSettings,
    SignatureDoorSettings,
    DatabaseSettings,
    LanceSessionCaps,
    CatalogStore,
    CatalogControlBusSettings,
    CatalogLineageSettings,
    CatalogMaintenanceSettings,
    CatalogDeclarationSettings,
    CatalogVendingSettings,
    CatalogAuthzSettings,
    BaseSettings,
):
    """All settings of the catalog."""

    # With `validate_by_name` a variable named like the bare field is read too. `env_prefix` keeps that to `LANCE_` names,
    # so that a field `address` is not set by an unrelated `$ADDRESS`.
    model_config = SettingsConfigDict(validate_by_name=True, validate_by_alias=True, env_prefix="LANCE_", alias_generator=env_alias("LANCE"), extra="ignore")

    #: The message bus the events are published on.
    bus: BusSettings = Field(default_factory=BusSettings)

    #: The `lance_namespace` implementation that stores the names.
    impl: str = Field(default="dir", alias="LANCE_REST_IMPL")
    #: The path prefix the gateway publishes the catalog under, which the catalog removes itself. The gateway must forward it
    #: unchanged: one that rewrites paths decodes them first (Traefik 3.7.8), and a name with `%2F` would arrive as two.
    public_path_prefix: str = Field(default="", pattern=r"^(/[^/]+)*$", alias="LANCE_PUBLIC_PATH_PREFIX")
    #: The version the image was built as, which the image sets itself. Empty in one built without a version.
    image_version: str = Field(default="", alias="RASK_IMAGE_VERSION")
    #: Whether `/docs` and the OpenAPI schema are served. They need no authentication.
    docs_enabled: bool = Field(default=False, alias="LANCE_REST_DOCS")
    #: The places outside the catalog's storage that blob columns may point to, each a base URI with the warehouses that may
    #: use it. Security: the catalog reads such a pointer with its own identity, so one that could be chosen freely would
    #: read whatever the catalog can reach.
    external_blob_bases: dict[str, list[str]] = Field(default_factory=dict, alias="LANCE_EXTERNAL_BLOB_BASES")

    @field_validator("events_relay_period_seconds")
    @classmethod
    def _a_relay_runs(cls, period: float) -> float:
        if period <= 0:
            raise ValueError(
                f"LANCE_EVENTS_RELAY_PERIOD_SECONDS={period} runs no relay of events owed, which alone judges what a door that stopped "
                "left filed; give it a positive period"
            )
        return period

    @field_validator("external_blob_bases")
    @classmethod
    def _each_base_names_its_warehouses(cls, bases: dict[str, list[str]]) -> dict[str, list[str]]:
        unscoped = sorted(base for base, warehouses in bases.items() if not base.strip() or not warehouses or not all(w.strip() for w in warehouses))
        if unscoped:
            raise ValueError(f"LANCE_EXTERNAL_BLOB_BASES: each approved base names the warehouses it is approved for, and {unscoped} name none")
        return {base.strip(): [w.strip() for w in warehouses] for base, warehouses in bases.items()}

    @property
    def external_blob_base_list(self) -> list[str]:
        """Every approved external blob base, whichever warehouse may use it."""
        return list(self.external_blob_bases)

    def external_blob_bases_for(self, warehouse: str) -> list[str]:
        """The external blob bases that tables of `warehouse` may use."""
        return [base for base, warehouses in self.external_blob_bases.items() if warehouse in warehouses]

    #: Comma-separated base URIs, on the catalog's own store, over which a create may spread its data files. Security: a
    #: request may name only a base on this list, or it could write to any bucket the catalog can reach. Empty allows none.
    multibase_data_bases: str = Field(default="", alias="LANCE_MULTIBASE_DATA_BASES")

    @property
    def multibase_data_base_list(self) -> list[str]:
        """The parsed `multibase_data_bases`."""
        return [b.strip() for b in self.multibase_data_bases.split(",") if b.strip()]

    #: Days a dropped table can be restored, a fraction allowed. At 0 a drop deletes the files at once. The deadline is
    #: written at the drop, so a change here does not affect tables already dropped.
    trash_grace_days: float = Field(default=0, ge=0, le=365, alias="LANCE_TRASH_GRACE_DAYS")
    #: Comma-separated names of the platform's other buckets, which no warehouse may be created on.
    reserved_buckets: str = Field(default="", alias="LANCE_RESERVED_BUCKETS")

    @property
    def reserved_bucket_set(self) -> frozenset[str]:
        """The buckets no warehouse may be created on: the catalog's own, the shared data bases' and `reserved_buckets`.

        Security: a warehouse on one of them would give its project control over every other project's data there.
        """
        named = {b.strip() for b in self.reserved_buckets.split(",") if b.strip()}
        for uri in (self.root, self.registry_root, *self.multibase_data_base_list):
            if on_s3(uri) and (bucket := split_s3_uri(uri)[0]):
                named.add(bucket)
        return frozenset(named)

    #: Whether sign-ins, allowed and denied requests and vended credentials are written to the audit log.
    audit_enabled: bool = Field(default=True, alias="RASK_AUDIT_ENABLED")

    #: Bytes of the largest Arrow write; more is answered 413. The whole body is held in memory.
    max_body_bytes: int = Field(default=256 * 1024 * 1024, ge=1, alias="LANCE_MAX_BODY_BYTES")
    #: Bytes of the largest body on every other route, at most `max_body_bytes`. A JSON body is parsed on the event loop, so
    #: every request waits while a large one is read.
    max_json_body_bytes: int = Field(default=8 * 1024 * 1024, ge=1, alias="LANCE_MAX_JSON_BODY_BYTES")

    #: Arrow writes accepted at once; more are answered 429 before their body is read. 0 sets no limit on their number.
    max_concurrent_writes: int = Field(default=16, ge=0, alias="LANCE_MAX_CONCURRENT_WRITES")
    #: Bytes the rows of the Arrow writes accepted at once may take together. A write counts for its body as it is sent, then
    #: for its rows unpacked, each with a value of its own, and cast to the table's types; the rows of a merge and JSON count
    #: for more. The one that passes the limit is answered 429 before that step. In memory a write takes up to about four
    #: times what it counts for, so the writes together take up to about four times this.
    max_concurrent_write_bytes: int = Field(default=512 * 1024 * 1024, ge=1, alias="LANCE_MAX_CONCURRENT_WRITE_BYTES")

    #: Seconds until a request without an answer gets 503. Its work continues, so a value below the slowest normal request,
    #: a cascade delete, reports changes as failed that then succeed.
    request_deadline_seconds: float = Field(default=300.0, gt=0, alias="LANCE_REQUEST_DEADLINE_SECONDS")
    #: The `host:port` of the rows pods, which every request of a door that reads or rewrites rows is passed on to
    #: (`catalog.api.row_doors`). Empty, this process serves those doors itself. The rows pods must not be given it.
    rows_address: str = Field(default="", pattern=r"^([^\s/:@]+:[0-9]+)?$", alias="LANCE_ROWS_ADDRESS")
    #: Whether this process runs the catalog's timers, backfills and control lane. No door needs its own process to run them:
    #: what they leave behind is in the database and the stores, which every process of the catalog shares.
    background_work: bool = Field(default=True, alias="LANCE_BACKGROUND_WORK")
    #: A port that answers `/livez` and `/readyz` from a thread of its own, so that a burst of requests does not delay a
    #: probe. Unset, only the serving port answers them.
    probes_port: int | None = Field(default=None, ge=1, le=65535, alias="LANCE_PROBES_PORT")
    #: Threads for blocking calls. More do not run more Python at once, and they slow the event loop. Unset, anyio's 40.
    request_threads: int | None = Field(default=None, ge=1, le=256, alias="LANCE_REQUEST_THREADS")

    @property
    def json_body_cap(self) -> int:
        """The body limit of every route but the Arrow writes."""
        return min(self.max_json_body_bytes, self.max_body_bytes)

    @model_validator(mode="after")
    def _writers_leave_threads_for_readers(self) -> Self:
        """Refuse a thread pool that writers could fill, because no read would then find a thread."""
        if self.request_threads is None:
            return self
        if not self.max_concurrent_writes:
            raise ValueError("LANCE_MAX_CONCURRENT_WRITES=0 admits every write at once, so LANCE_REQUEST_THREADS cannot keep a thread for reads; set a cap")
        writers = self.max_concurrent_writes + COMMIT_TURN_THREAD_WAITERS
        if writers >= self.request_threads:
            raise ValueError(
                f"LANCE_MAX_CONCURRENT_WRITES ({self.max_concurrent_writes}) and the {COMMIT_TURN_THREAD_WAITERS} threads that may wait for a commit "
                f"turn must stay below LANCE_REQUEST_THREADS ({self.request_threads}), or writers hold every thread and reads wait"
            )
        return self

    @model_validator(mode="after")
    def _the_largest_write_is_admitted(self) -> Self:
        """Refuse a limit on the writes' bytes that the largest write could never come under, however often it is sent."""
        if self.max_concurrent_write_bytes < self.max_body_bytes:
            raise ValueError(
                f"LANCE_MAX_CONCURRENT_WRITE_BYTES ({self.max_concurrent_write_bytes}) must be at least LANCE_MAX_BODY_BYTES "
                f"({self.max_body_bytes}), or a write of that size is answered 429 every time"
            )
        return self

    @model_validator(mode="after")
    def _validate_lineage(self) -> Self:
        """Refuse events that are switched on without a bus, since every change would go unannounced and unnoticed."""
        on_the_bus = [
            switch
            for switch, on in (
                ("LANCE_LINEAGE_EMIT_ENABLED", self.lineage_emit_enabled),
                ("LANCE_CONTROL_EMIT_ENABLED", self.control_emit_enabled),
            )
            if on
        ]
        if on_the_bus and not self.bus.url:
            raise ValueError(f"RASK_BUS_URL is required for what {' and '.join(on_the_bus)} publish: this process is named no bus")
        return self

    @model_validator(mode="after")
    def _validate_vended_encryption(self) -> Self:
        """Refuse a KMS key that is not named by its ARN, since a vended credential could not be allowed to use it."""
        if self.vending_mode != "web_identity" or self.s3_server_side_encryption not in SSE_KMS_ALGORITHMS:
            return self
        if not _KMS_KEY_ARN.fullmatch(self.s3_sse_kms_key_id or ""):
            raise ValueError(
                f"LANCE_S3_SSE_KMS_KEY_ID must be the KMS key ARN under {self.s3_server_side_encryption} vending, since a vended session "
                f"policy grants a key only by its key ARN (got {self.s3_sse_kms_key_id!r})"
            )
        return self

    @model_validator(mode="after")
    def _validate_store_identity(self) -> Self:
        """Refuse a store identity that is doubled, or would send the catalog's token to the public AWS STS.

        A key pair used without a token is checked at startup, by `require_env_pair`.
        """
        if self.vending_mode == "web_identity" and self.s3_web_identity_token_file is None:
            raise ValueError("LANCE_VENDING_MODE=web_identity exchanges the catalog's own token: set LANCE_S3_WEB_IDENTITY_TOKEN_FILE")
        require_one_store_identity(self.web_identity, env_pair=self.env_pair, prefix="LANCE")
        return self


@lru_cache
def get_settings() -> Settings:
    """The process's settings, read from the environment once."""
    return Settings()


@lru_cache
def _session_caps() -> LanceSessionCaps:
    return LanceSessionCaps()


def shared_lance_session() -> lance.Session:
    """The process's one Lance session, to pass to every open so that they share a cache of limited size.

    Without it an open takes Lance's default ceilings of 7 GiB. A new version is never answered from the cache, but an old
    one may be even after its files are deleted (pylance 12.0.0). To see what the store really holds, open with
    `fresh_session`.
    """
    from lakehouse.lancekit.lance_session import lance_session  # noqa: PLC0415 — start-up cost

    return lance_session(*_affordable_caps())


def _affordable_caps() -> tuple[int, int]:
    """The configured ceilings in bytes, lowered to what the container's memory limit affords."""
    from lakehouse.lancekit.lance_session import affordable_cache_bytes  # noqa: PLC0415 — start-up cost

    caps = _session_caps()
    return affordable_cache_bytes(caps.lance_metadata_cache_mb << 20, caps.lance_index_cache_mb << 20)
