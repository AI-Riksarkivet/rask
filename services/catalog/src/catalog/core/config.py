"""Application settings (pydantic-settings).

Produces the ``properties`` map for the native ``lance_namespace`` backend and
the ``storage_options`` for direct pylance access. The catalog's own values come
from ``LANCE_*`` environment variables; the OIDC/FGA knobs are the estate's and
come from ``GovernedAuthSettings`` under ``RASK_OIDC_*`` / ``RASK_FGA_*``.
Object-store credentials are required (no silent fallback) so a misconfigured
deployment fails fast at boot.
"""

import re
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
from lakehouse.naming import CATALOG_DELIMITER
from lakehouse.records import commit_turns
from lakehouse.storage.credential import S3KeyPair
from lakehouse.storage.objectfs import SSE_KMS_ALGORITHMS, StoreTimeouts, lance_storage_options
from lakehouse.storage.options import StorageOptions, on_s3
from lakehouse.storage.store_session import StoreIdentitySettings, env_alias, key_pair_in_force, require_one_store_identity
from lakehouse.storage.uri import split_s3_uri


if TYPE_CHECKING:
    # Type-only: `lance` is a heavy import and this module is read by every catalog process at boot.
    import lance


_STORAGE_PREFIX = "storage."

#: What every connection the catalog's pods open to its database reports to the server, so an operator tells the
#: catalog's sessions apart from maintenance's.
DATABASE_APPLICATION_NAME: Final = "rask-catalog"

#: A KMS key named by its ARN (`arn:<partition>:kms:<region>:<account>:key/<id>`, a multi-region `mrk-` id included). A
#: policy grants a key's use only through its key ARN; an alias or a bare id names no key there ([[LH-262]]).
_KMS_KEY_ARN: Final = re.compile(r"arn:aws(?:-[a-z]+)*:kms:[a-z0-9-]+:\d{12}:key/[A-Za-z0-9-]+")

#: Which object-store budget a connection runs under (`CatalogReadBounds`).
StorePlane = Literal["metadata", "data"]


class LanceSessionCaps(BaseSettings):
    """The two Lance cache ceilings, and NOTHING else — so opening a dataset costs no credential.

    SPLIT OUT OF :class:`Settings` DELIBERATELY. `shared_lance_session` needs exactly these two
    integers, both defaulted, yet it built the whole catalog `Settings` to read them — and that model
    REQUIRES `LANCE_S3_ACCESS_KEY_ID` / `LANCE_S3_SECRET_ACCESS_KEY`. So every local `dir`-backend open
    was coupled to credentials it never uses, and a process that legitimately holds none could not open
    a dataset at all.

    MEASURED 2026-09-16, which is what made it a defect rather than an inefficiency: five tests in
    `services/maintenance/tests/test_compaction_runs_off_the_pod.py` and three in
    `tests/integration/test_create_properties_land_on_the_dataset.py` failed in isolation and passed
    only when an unrelated module had already put those variables in the environment — the suite's
    result depended on collection order. The alternative fix was to hand the suite fake credentials,
    which would have taught it to be comfortable with a credential arriving through the environment.
    The estate's rule is that a secret reaches a workload from ESO, the secret store or STS and
    never from env, so a test harness that needs one to open a local file is the wrong shape to
    normalise.

    Inherited by `Settings` rather than duplicated: two definitions of one default is the failure this
    estate keeps finding, and the aliases stay the single spelling operators already set.
    """

    model_config = SettingsConfigDict(validate_by_name=True, validate_by_alias=True, env_prefix="LANCE_", extra="ignore")

    #: The bounded Lance caches this process is willing to hold (#102 / [[LH-096]]). Lance's own defaults
    #: are 1 GiB metadata + 6 GiB index, which dwarf the 512 Mi limit every lakehouse pod runs under —
    #: and a bare `lance.dataset()` mints those ceilings per open and discards them WITH the handle, so
    #: the cache never engages at all. Named settings rather than literals because a literal cannot
    #: track `resources.limits.memory`: raise the pod and these should follow, lower it and they must.
    #: `shared_lance_session` clamps them to the container on top of whatever is set here.
    lance_metadata_cache_mb: int = Field(default=128, ge=8, alias="LANCE_METADATA_CACHE_MB")
    lance_index_cache_mb: int = Field(default=256, ge=8, alias="LANCE_INDEX_CACHE_MB")


class CatalogStorageSettings(StoreIdentitySettings):
    """The object store this catalog reads and writes through.

    Split out of the 464-line `Settings` ([[LH-113]]) so one domain's configuration can be read,
    changed and reasoned about without the other six in the way. Composed onto `Settings` exactly as
    `LanceSessionCaps` and the estate-wide `GovernedAuthSettings` already are, so `Settings` exposes
    every one of its fields, aliases and defaults.
    """

    #: The scheme here is the ONLY source of `storage.allow_http` (see `namespace_properties`).
    #: It was a separate bool the chart pinned to "true" for every deployment, which let a TLS
    #: endpoint keep permission to fall back to plaintext — silent, because object_store consults
    #: the flag only when a request would otherwise be refused. One fact, so the two cannot disagree.
    s3_endpoint: str = Field(default="http://rask-rustfs:9000", alias="LANCE_S3_ENDPOINT")
    # The catalog's identity at the store is `StoreIdentitySettings`' (LANCE_S3_WEB_IDENTITY_TOKEN_FILE and the rest): its
    # own IO and every vend sign with sessions its token is exchanged for, and it reads no key pair from anywhere.
    s3_virtual_hosted: bool = Field(default=False, alias="LANCE_S3_VIRTUAL_HOSTED")
    #: ENCRYPTION AT REST, carried INTO the vended credential (§ J5). A client vended credentials writes
    #: straight to object storage with the catalog out of the path, so whatever the estate intends must
    #: travel in the storage options or it does not happen.
    #:
    #: Key names and their contract are verified against `lance_docs/lance/guide/object_store.md:296-298`, and
    #: `lance_storage_options` REFUSES an invalid pairing rather than passing it on: object_store drops
    #: an option it does not recognise, so a wrong value here would land plaintext under a config that
    #: claims encryption — the one failure with no later signal.
    #:
    #: Unset is every deployment's behaviour today: whatever the bucket does.
    s3_server_side_encryption: str | None = Field(default=None, alias="LANCE_S3_SERVER_SIDE_ENCRYPTION")
    s3_sse_kms_key_id: str | None = Field(default=None, alias="LANCE_S3_SSE_KMS_KEY_ID")
    s3_sse_bucket_key_enabled: bool | None = Field(default=None, alias="LANCE_S3_SSE_BUCKET_KEY_ENABLED")
    #: The object-store endpoint every vended credential names, for a client reaching the store from where it
    #: runs ([[LH-489]]). The catalog's own `s3_endpoint` may be an address only the cluster resolves
    #: (`rask-rustfs:9000`), and pylance applies a vended `endpoint` over the client's own (measured on pylance
    #: 13.0.0, both `endpoint` and `aws_endpoint` lose), so a client off the cluster writes only to what is
    #: vended here. Unset, the catalog vends its own `s3_endpoint`. In production the platform names the
    #: store's public address.
    s3_vended_endpoint: str | None = Field(default=None, alias="LANCE_S3_VENDED_ENDPOINT")

    @property
    def vended_store_endpoint(self) -> str:
        """The endpoint a vended credential names: `s3_vended_endpoint`, else the catalog's own."""
        return self.s3_vended_endpoint or self.s3_endpoint


class CatalogReadBounds(BaseSettings):
    """How long one object-store call, and how much memory one read, may cost this process ([[LH-247]]).

    The catalog serves requests, so a store that stops answering must cost the caller a prompt 503 and
    not a worker held for minutes, and a read whose answer is sized by the DATA must cost a bounded
    amount of the pod. Named settings rather than literals for the reason `LanceSessionCaps` gives: they
    must follow `resources.limits.memory` and the store's latency, which a literal cannot.
    """

    model_config = SettingsConfigDict(validate_by_name=True, validate_by_alias=True, env_prefix="LANCE_", extra="ignore")

    #: Object-store call bounds, in TWO PLANES (`lakehouse.storage.objectfs.StoreTimeouts` holds the
    #: measurements). object_store's request timeout covers the WHOLE request, body included, so one
    #: budget cannot serve both a manifest read and a 5 MiB upload part.
    #:
    #: THE METADATA PLANE (`store_*`) is the native namespace connection: every describe, list, declare
    #: and version lookup, which is also the first store call every data door makes, so a store that has
    #: stopped answering is found here and answered 503. NO CLIENT RETRY: Lance re-issues a failed
    #: listing itself (six attempts per open, measured on pylance 12.0.0), so a client retry multiplies
    #: every outage by six more, and a 503 is retryable by the caller. Measured with these defaults on
    #: pylance 12.0.0: a dataset open against a store that drops packets failed in 14.5 s, against one
    #: that never answers in 32.8 s.
    store_connect_timeout_s: float = Field(default=2.0, gt=0, alias="LANCE_STORE_CONNECT_TIMEOUT_S")
    store_request_timeout_s: float = Field(default=5.0, gt=0, alias="LANCE_STORE_REQUEST_TIMEOUT_S")
    store_max_retries: int = Field(default=0, ge=0, alias="LANCE_STORE_MAX_RETRIES")
    store_retry_window_s: int = Field(default=5, ge=0, alias="LANCE_STORE_RETRY_WINDOW_S")
    #: THE DATA PLANE (`data_store_*`, with the same connect bound) is every handle that moves rows: the
    #: pylance opens the doors read and write through (`StorageOptionsDep`) and the native connection the
    #: native data operations run on (`DataNamespaceDep`). Its request bound is sized to the transfer, not
    #: to a metadata call: measured on pylance 12.0.0 through a proxy capping a moto store at 8 MB/s, a
    #: 100 MB write took 14.1 s and a 100 MB full read 13.3 s under these defaults, and BOTH FAILED under
    #: the metadata plane's (a 5 MiB part ran its 5 s and was cut off). The connect bound still finds a
    #: store that has dropped off the network in seconds.
    data_store_request_timeout_s: float = Field(default=120.0, gt=0, alias="LANCE_DATA_STORE_REQUEST_TIMEOUT_S")
    data_store_max_retries: int = Field(default=3, ge=0, alias="LANCE_DATA_STORE_MAX_RETRIES")
    data_store_retry_window_s: int = Field(default=300, ge=0, alias="LANCE_DATA_STORE_RETRY_WINDOW_S")

    #: Lance's process scan defaults, applied at boot by `catalog.main.bound_lance_scans` to every scan
    #: this process builds: the native backend's (`/query`, `analyze_plan`), which take no scanner
    #: option from Python, and the change feed's. Lance's own are a 2 GB IO buffer
    #: (`lance_docs/lance/guide/performance.md:303-305`) and 8,192-row batches whatever their width, which is 32 MiB of
    #: 1024-dim float32 vectors per batch (`lance_docs/lance/guide/performance.md:338-343`, which suggests 1,024 rows for those).
    scan_io_buffer_mb: int = Field(default=32, ge=1, alias="LANCE_SCAN_IO_BUFFER_MB")
    scan_batch_rows: int = Field(default=1024, ge=1, alias="LANCE_SCAN_BATCH_ROWS")
    #: The most bytes one `/query` answer may carry. The native backend materialises the whole answer
    #: in one buffer before the first byte is sent, so `k` (plus `offset`) is capped by the projected
    #: row width to stay inside this.
    query_max_response_mb: int = Field(default=16, ge=1, alias="LANCE_QUERY_MAX_RESPONSE_MB")

    @property
    def store_timeouts(self) -> StoreTimeouts:
        return StoreTimeouts(
            connect_s=self.store_connect_timeout_s,
            request_s=self.store_request_timeout_s,
            max_retries=self.store_max_retries,
            retry_window_s=self.store_retry_window_s,
        )

    @property
    def data_store_timeouts(self) -> StoreTimeouts:
        return StoreTimeouts(
            connect_s=self.store_connect_timeout_s,
            request_s=self.data_store_request_timeout_s,
            max_retries=self.data_store_max_retries,
            retry_window_s=self.data_store_retry_window_s,
        )


class CatalogStore(CatalogStorageSettings, CatalogReadBounds):
    """Where the catalog keeps its tables and its control records, and how it reaches them under the credential in force.

    What a function takes when the store is all it reads: the roots, and the options and properties a Lance or
    object-store call is opened with. Most of the catalog reads nothing else of its configuration.
    """

    root: str = Field(default="s3://lance-catalog", alias="LANCE_REST_ROOT")
    control_root: str = Field(default="", alias="LANCE_CONTROL_ROOT")

    @property
    def registry_root(self) -> str:
        """Where the control records live, the warehouse registry among them (defaults to the catalog `root` bucket)."""
        return self.control_root or self.root

    def s3_key_pair(self) -> S3KeyPair:
        """What the catalog signs object-store requests with: the session its token was exchanged for, or the environment's pair.

        Raises:
            StoreCredentialUnavailableError: No unexpired session is held (503).
        """
        return key_pair_in_force(self.web_identity, self.env_pair)

    def namespace_properties(self, *, root: str | None = None, plane: StorePlane = "metadata") -> dict[str, str]:
        """Return properties for ``lance_namespace.connect(impl, properties)``, bounded for ``plane``.

        ``root`` lets a WAREHOUSE-rooted connection differ from the estate default; the ``storage.``
        property vocabulary is spelled here once, because a caller composing these names itself is how
        one of them drifts.

        THE ENDPOINT IS NOT OVERRIDABLE, and that is the [[LH-205]] invariant stated as a signature: these
        properties carry the estate's own credential, so the only store they may address is the estate's.
        A warehouse record naming another store is refused before a connection is built
        (``catalog.core.store_endpoint``); its credential would belong in the secret store
        with the record naming a reference, and no door consumes one yet.

        The ``storage.`` properties are :meth:`storage_options` in clear, at the call that connects: the ``dir`` namespace
        hands each to Lance's object store with the prefix removed
        (`lance_docs/ns_catalog/namespace/supported-catalogs/lance-dir.md:21`). The credential is the one in force when
        this is called (:meth:`s3_key_pair`), so a caller holding the result past a renewal holds a session the store will
        expire.
        """
        return {
            "root": root or self.root,
            # The `__manifest` rewrite builds no index of its own ([[LH-251]]). Measured over moto at 100 and 1,000
            # objects on pylance 13.0.0, the spec's three indexes made a create 16 store requests instead of 12 and a
            # describe 6 instead of 3: the unindexed table is one data file, read in one GET. Set, not left to the
            # backend's default, so a default that changes does not change this.
            "inline_optimization_enabled": "false",
            # A table is a row of this root's `__manifest`, and nothing else. Left on, the backend's compatibility mode
            # also reads every `<name>.lance` directory at the root as a table of the root namespace
            # (`lance_docs/ns_catalog/namespace/supported-catalogs/lance-dir.md` § ListTables; measured on pylance
            # 13.0.0: the root listing named such a directory, and describe opened it), bytes the catalog holds no record,
            # claim or grant for ([[LH-295]]).
            "dir_listing_enabled": "false",
            **{f"{_STORAGE_PREFIX}{key}": value for key, value in self.storage_options(plane=plane).in_clear().items()},
        }

    def timeouts_for(self, plane: StorePlane) -> StoreTimeouts:
        """The object-store call bounds of ``plane`` (see `CatalogReadBounds`)."""
        return self.store_timeouts if plane == "metadata" else self.data_store_timeouts

    def storage_options(self, *, plane: StorePlane = "metadata") -> StorageOptions:
        """The catalog's own object-store options, under the credential in force (:meth:`s3_key_pair`), bounded for ``plane``.

        ``allow_http`` is derived from the endpoint's scheme (:func:`lance_storage_options`), never set on its own, so a TLS
        endpoint cannot keep permission to fall back to plaintext.
        """
        options = lance_storage_options(self.s3_endpoint, self.s3_key_pair(), self.s3_region, virtual_hosted=self.s3_virtual_hosted)
        return options.with_options(self.timeouts_for(plane).storage_options())


class CatalogControlBusSettings(BaseSettings):
    """The control lane: where governance events are published and staged.

    Split out of the 464-line `Settings` ([[LH-113]]) so one domain's configuration can be read,
    changed and reasoned about without the other six in the way. Composed onto `Settings` exactly as
    `LanceSessionCaps` and the estate-wide `GovernedAuthSettings` already are, so `Settings` exposes
    every one of its fields, aliases and defaults.
    """

    # Control-plane change-events (opt-in, best-effort — the governance/metadata stream, distinct from the
    # OpenLineage data events above). When on, mutations publish a `CatalogControlEvent` on the
    # `catalog.control.v1` topic over this process's own connection to the bus, and each replica follows it on that
    # connection by reading its stream by sequence (`api/control_lane.py`), and the poll endpoint reads the same stream.
    # Off by default, like lineage.
    control_emit_enabled: bool = Field(default=False, alias="LANCE_CONTROL_EMIT_ENABLED")
    #: How long one publish on the bus may take, an OpenLineage event's and a control event's alike: a bus that does
    #: not answer fails the publish, which stays staged, and never holds the request that made it.
    publish_timeout_seconds: float = Field(default=5.0, ge=0.1, alias="RASK_PUBLISH_TIMEOUT_SECONDS")
    #: The most events one `GET /management/v1/events` answer reads off the stream, and the window a new poller is
    #: answered (the last this many). Each is one read by sequence on the bus.
    control_page_size: int = Field(default=512, ge=1, alias="LANCE_CONTROL_PAGE_SIZE")
    #: The CONTROL lane's outbox prefix — and it must NOT be the lineage one. Each prefix is drained
    #: by a lane-specific relay that re-ingests what it finds, so sharing would feed each relay the
    #: other lane's events.
    #:
    #: Why the control lane needs one at all: `BusControlEmitter.emit` swallows a publish failure by
    #: design — it is called after the change is already made and audited, so raising would turn a
    #: delivered mutation into a 500 — so unstaged, a NATS blip loses the event with every pod green.
    #: Staged, the event survives to be re-published.
    control_outbox_uri: str = Field(default="", alias="LANCE_CONTROL_OUTBOX_URI")
    #: Seconds between two ticks of the relay that drains `control_outbox_uri` (`catalog/api/control_relay.py`), on the
    #: catalog's own timer (`catalog/api/timers.py`). 0 = no relay: staging still happens, and nothing republishes it.
    control_relay_period_seconds: float = Field(default=0, ge=0, alias="LANCE_CONTROL_RELAY_PERIOD_SECONDS")


class CatalogLineageSettings(BaseSettings):
    """How a write's provenance leaves this service.

    Split out of the 464-line `Settings` ([[LH-113]]) so one domain's configuration can be read,
    changed and reasoned about without the other six in the way. Composed onto `Settings` exactly as
    `LanceSessionCaps` and the estate-wide `GovernedAuthSettings` already are, so `Settings` exposes
    every one of its fields, aliases and defaults.
    """

    # Lineage emission (opt-in). When enabled, the catalog emits an OpenLineage event to the lineage
    # service on a table write — fire-and-forget + best-effort, so the lineage service being down can
    # never block or fail a catalog write. The catalog is the only component that knows the verified
    # principal, so it is the authoritative source of "who created/changed a table" (author = token.subject).
    # It is published on NATS JetStream over this process's own connection (`lakehouse.events.bus`), the one transport.
    lineage_emit_enabled: bool = Field(default=False, alias="LANCE_LINEAGE_EMIT_ENABLED")
    #: The topic the emitter publishes on. Versioned: a breaking schema change is a new ``.vN``.
    lineage_topic: str = Field(default="lineage.events.v1", alias="RASK_LINEAGE_TOPIC")
    lineage_job_namespace: str = Field(default="lance-catalog", alias="LANCE_LINEAGE_JOB_NAMESPACE")
    #: The namespace every table's OpenLineage dataset is named under: this catalog's endpoint,
    #: ``lance-namespace://<host><prefix>`` ([[LH-553]], OpenLineage's dataset naming: a catalog's tables are named by the
    #: catalog serving them). The chart renders it from the release's public host (`rask.lineageDatasetNamespace`), so
    #: two estates' ``acme$bronze$t`` are two datasets in one graph backend.
    lineage_dataset_namespace: Annotated[str, AfterValidator(require_dataset_namespace)] = Field(
        default=DEFAULT_DATASET_NAMESPACE, alias="LANCE_LINEAGE_DATASET_NAMESPACE"
    )
    #: Stage lineage events here before publishing (docs/RESILIENCE.md gap #1, the estate's #1
    #: weakness). EMPTY = today's behaviour exactly: `publish_with_outbox` degrades to a plain
    #: publish when this is unset, so the wiring is inert until a deployment opts in.
    #:
    #: Why it matters HERE specifically: the catalog's emit is inline-awaited and best-effort AFTER the
    #: Lance write commits, so a crash between the write and the publish loses the event. The data
    #: exists and the graph never learns of it — and because the catalog's write announcement is what a
    #: user's pipeline reads off lineage's `GET /events` to start its next hop, a lost one does not merely
    #: under-report provenance: the next tier's run silently never happens.
    lineage_outbox_uri: str = Field(default="", alias="LANCE_LINEAGE_OUTBOX_URI")
    #: The namespace this catalog keeps for provenance (ADR 0158): lineage's commit feed and edge list are tables
    #: in it, governed like any other. The catalog creates it at boot, protects it, and never announces a write
    #: under it on lineage, because lineage records every announcement as a row of those tables. Empty, the code
    #: default, keeps no such namespace; the chart names one whenever it deploys lineage. It lies in the estate's own
    #: warehouse (``lance_catalog$provenance``), whose root is this catalog's own.
    provenance_namespace: str = Field(default="", alias="LANCE_PROVENANCE_NAMESPACE")
    #: The principals that write the provenance namespace: lineage's service-account principal
    #: (`kubernetes~system:serviceaccount:<ns>:<sa>`). Each is granted `writer` on the namespace at boot, which
    #: reaches every table in it and nothing outside it. A bare name is refused when the settings are read.
    provenance_writers: list[PrincipalKey] = Field(default_factory=list, alias="LANCE_PROVENANCE_WRITERS")
    #: The accounts the release that deploys this catalog renders (the chart's `lance.ownAccounts`, the list its bootstrap
    #: hook converges): the boot takes back a `writer` on the provenance namespace that `provenance_writers` no longer
    #: names only from one of these, so a `writer` granted at the namespace's access door to any other account stands
    #: ([[LH-563]]). A bare name is refused when the settings are read. Empty, the code default, takes back none.
    own_accounts: list[PrincipalKey] = Field(default_factory=list, alias="LANCE_OWN_ACCOUNTS")
    #: The versions maintenance keeps of each provenance table: the namespace's maintenance policy (keep the last N),
    #: which the catalog writes at boot, so the history every open of those tables lists stays short ([[LH-529]]). No
    #: lineage read holds a version longer than one read. Unset, the catalog removes the policy it wrote while it stands as
    #: written, and the sweep's global retention applies; a hold set through the policy door stands.
    provenance_retain_versions: int | None = Field(default=None, ge=1, le=100_000, alias="LANCE_PROVENANCE_RETAIN_VERSIONS")


class CatalogMaintenanceSettings(BaseSettings):
    """The maintenance lane this catalog hands work to.

    Split out of the 464-line `Settings` ([[LH-113]]) so one domain's configuration can be read,
    changed and reasoned about without the other six in the way. Composed onto `Settings` exactly as
    `LanceSessionCaps` and the estate-wide `GovernedAuthSettings` already are, so `Settings` exposes
    every one of its fields, aliases and defaults.
    """

    # Maintenance: when true, reject mutating /v1 requests with 503 + Retry-After — for
    # zero-downtime model/schema migration windows. Default off (no-op).
    maintenance_read_only: bool = Field(default=False, alias="LANCE_MAINTENANCE_READ_ONLY")
    #: ADR 0138's grace period: how long after an erasure's notice its pinning tags and branches are released
    #: (`catalog.services.erasure_release`). An owner-set chart value; nothing cancels or extends one release.
    erasure_release_grace_days: int = Field(default=7, ge=0, alias="LANCE_ERASURE_RELEASE_GRACE_DAYS")
    #: How long after an erasure obligation is recorded it is due ([[LH-493]], ADR 0163). GDPR asks for erasure "without
    #: undue delay and in any event within one month" (Art. 12(3)). An owner-set chart value; an obligation still open past
    #: it is shown overdue, and nothing in the catalog acts on it.
    erasure_deadline_days: int = Field(default=30, ge=1, alias="LANCE_ERASURE_DEADLINE_DAYS")
    #: Seconds between two ticks of the timer that releases what is due (`catalog/api/erasure_release.py`). 0 = no
    #: timer, so a deployment schedules releases that nothing performs: the chart sets it.
    erasure_release_period_seconds: float = Field(default=0, ge=0, alias="LANCE_ERASURE_RELEASE_PERIOD_SECONDS")
    #: Seconds between two ticks of the timer that announces every committed version lineage's feed lacks, on each table a
    #: door filed a commit for (`catalog/api/commit_reconcile.py`, [[LH-497]]). 0 = no timer, so an announcement lost
    #: between a commit and its staging is never made and the entries doors file are never removed: the chart requires
    #: a period.
    commit_reconcile_period_seconds: float = Field(default=0, ge=0, alias="LANCE_COMMIT_RECONCILE_PERIOD_SECONDS")
    #: Whether a branch delete hides the branch where its table's warehouse keeps drops ([[LH-429]], ADR 0229). The hiding
    #: stands on Lance behaviour its format does not describe, so it has a switch of its own ([[LH-604]]): off, every
    #: branch delete destroys, and a branch already hidden is still listed, restored and deleted at its deadline.
    branch_trash_enabled: bool = Field(default=True, alias="LANCE_BRANCH_TRASH_ENABLED")
    #: Seconds between two ticks of the timer that deletes for good each hidden branch past its deadline
    #: (`catalog/api/branch_trash.py`, [[LH-429]]). 0 = no timer, so a branch a recoverable delete hid keeps its bytes.
    branch_trash_period_seconds: float = Field(default=0, ge=0, alias="LANCE_BRANCH_TRASH_PERIOD_SECONDS")
    #: Seconds between two walks of every claimed table for a committed version the feed lacks ([[XC-204]]): what counts a
    #: version committed past every door, which files no entry for the timer above to read. 0 = no timer.
    commit_walk_period_seconds: float = Field(default=0, ge=0, alias="LANCE_COMMIT_WALK_PERIOD_SECONDS")
    #: How old a version is before the reconciler looks for its announcement: the inline publish and the outbox relay
    #: deliver a commit's own announcement within it, so a younger one is still in flight, not lost.
    commit_reconcile_grace_seconds: int = Field(default=600, ge=0, alias="LANCE_COMMIT_RECONCILE_GRACE_SECONDS")
    #: How old a version may be and still be looked for: the feed keeps rows for its retention only, so a version older
    #: than that may have had its row pruned, and announcing it again would put a write back on the feed it left. Kept
    #: inside lineage's `eventsRetentionDays` by the chart.
    commit_reconcile_horizon_seconds: int = Field(default=86400, ge=1, alias="LANCE_COMMIT_RECONCILE_HORIZON_SECONDS")
    #: Seconds between two ticks of the timer that reclaims each root's ``__manifest`` history
    #: (`catalog/api/manifest_reclaim.py`, [[LH-251]]). 0 = no timer, so every namespace operation's version of the
    #: index is kept.
    manifest_reclaim_period_seconds: float = Field(default=0, ge=0, alias="LANCE_MANIFEST_RECLAIM_PERIOD_SECONDS")
    #: How old a ``__manifest`` version is before the reclaim removes it, and so how long a dropped namespace or table
    #: stays readable in the index's history. It also bounds how long the catalog holds a namespace connection
    #: (:attr:`connection_max_age_seconds`), which is what makes removing old versions safe for a connection.
    manifest_retain_seconds: int = Field(default=3600, ge=0, alias="LANCE_MANIFEST_RETAIN_SECONDS")

    @property
    def connection_max_age_seconds(self) -> float:
        """How long the catalog serves one namespace connection before it builds that connection again.

        A ``dir`` connection holds a ``__manifest`` version and reloads by probing only the version after it (lance
        v13.0.0 ``rust/lance-namespace-impls/src/dir/manifest.rs``, ``DatasetConsistencyWrapper::reload``): once the
        reclaim removes that successor, the connection never moves on, and the data file of the version it holds is gone
        too (measured on pylance 13.0.0: every call on it answered ``InternalError``). A connection built within this age
        last read the index after the successor was written, and the reclaim removes only versions older than
        :attr:`manifest_retain_seconds`; the factor of four leaves the rest of the retention for clocks that disagree.
        """
        return self.manifest_retain_seconds / 4

    #: The maintenance sweep's cleanup window (`maintenance.olderThanDays`), which an erasure report quotes as
    #: the last condition before the subject's bytes leave storage. Read here only to say it; the sweep owns it.
    erasure_cleanup_window_days: int = Field(default=7, ge=0, alias="LANCE_ERASURE_CLEANUP_WINDOW_DAYS")


class CatalogDeclarationSettings(BaseSettings):
    """What git declares of the estate's tenants, and the tick that converges the estate onto it ([[XC-213]], ADR 0206)."""

    #: The file holding the declaration: the projects, warehouses and service grants the chart renders from its
    #: values into a ConfigMap this catalog mounts (`catalog/services/declaration.py`). Empty = nothing is declared,
    #: and every tenant is made at its doors.
    declaration_file: str = Field(default="", alias="LANCE_DECLARATION_FILE")
    #: Seconds between two ticks of the timer that converges the estate onto that declaration
    #: (`catalog/api/declaration_converge.py`). 0 = no timer, so a declaration is mounted and never converged.
    declaration_converge_period_seconds: float = Field(default=0, ge=0, alias="LANCE_DECLARATION_CONVERGE_PERIOD_SECONDS")


class CatalogVendingSettings(BaseSettings):
    """Credential vending: which mode, and how long a vended credential lives.

    Split out of the 464-line `Settings` ([[LH-113]]) so one domain's configuration can be read,
    changed and reasoned about without the other six in the way. Composed onto `Settings` exactly as
    `LanceSessionCaps` and the estate-wide `GovernedAuthSettings` already are, so `Settings` exposes
    every one of its fields, aliases and defaults.
    """

    # Data-plane credential vending (see services/catalog/core/vending.py). Target = S3-compatible storage (RustFS in
    # development, AWS S3, Ceph RGW). Default "mode_b": server-mediated — no credential leaves the catalog.
    # "web_identity": every vend is a short-TTL session STS exchanges the catalog's OWN token for, narrowed to one table
    # and tier by an inline session policy (ADR 0170), so the vend's parent is the catalog's ServiceAccount and no key.
    # Client-DIRECT writes stage a manifest the catalog judges and finalizes (CreateTableVersion, ADR 0157); the vending
    # MODE is the separate CREDENTIAL mechanism. The chart turns `web_identity` on with the catalog's token mounted.
    vending_mode: Literal["mode_b", "web_identity"] = Field(default="mode_b", alias="LANCE_VENDING_MODE")
    vending_ttl_seconds: int = Field(default=900, ge=60, alias="LANCE_VENDING_TTL_SECONDS")


class CatalogAuthzSettings(BaseSettings):
    """Who this catalog trusts beyond the estate-wide rungs `GovernedAuthSettings` carries.

    Split out of the 464-line `Settings` ([[LH-113]]) so one domain's configuration can be read,
    changed and reasoned about without the other six in the way. Composed onto `Settings` exactly as
    `LanceSessionCaps` and the estate-wide `GovernedAuthSettings` already are, so `Settings` exposes
    every one of its fields, aliases and defaults.
    """

    #: THE IDENTITY THIS CATALOG SIGNS THE LINEAGE IT EMITS AS ([[LH-064]]), one variable on every signer
    #: (`RASK_SIGNING_IDENTITY`). With a secret store named (`RASK_SECRET_STORE_ADDR`) it decides whether the catalog signs at all: its private
    #: key is `signing-key-<its key name>` in the store (`signing_key_name`). Empty is an estate with no store to sign from, and it emits
    #: unsigned. On the estate it is the catalog's own service-account subject
    #: (`kubernetes~system:serviceaccount:<ns>:<sa>`), the subject its signed events are authored as.
    signing_identity: str = Field(default="", alias="RASK_SIGNING_IDENTITY")
    #: The MAINTENANCE identities — the sweep, and anything else that rewrites HOW a dataset is stored. Each is a
    #: PRINCIPAL (on the estate, maintenance's service-account principal), refused when it is a bare name; the tuple
    #: names the user it is (`fga_ids.user_object`).
    #:
    #: Maintenance compacts, optimizes indices and reclaims versions, and must hold ``maintainer`` and nothing
    #: else. The model keeps it apart from the data rungs in both directions (``can_maintain`` neither implies
    #: nor is implied by ``can_write_data``).
    #:
    #: Granted at the WAREHOUSE: ``namespace`` and ``table``
    #: both define ``maintainer ... or maintainer from parent``, so one tuple per tenant reaches every
    #: tier and every table below it, and the sweep's reach stays enumerable.
    #:
    #: EMPTY BY DEFAULT, on the same terms: an estate declaring nothing keeps exactly today's tuples.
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
    """Catalog + object-store configuration sourced from ``LANCE_*`` env vars.

    The OIDC/FGA knobs are NOT declared here. They are the estate's shared vocabulary and arrive from
    `GovernedAuthSettings` under `RASK_OIDC_*` / `RASK_FGA_*`; this class once carried a byte-identical
    twin of them, which is precisely how the copies drifted. So do the control door's mode and signer sets, from
    `SignatureDoorSettings` (`RASK_SIGNATURE_DOORS`, `RASK_CONTROL_SIGNER_ROLES`): the control lane in
    `api/control_lane.py` verifies each event against them before it acts ([[CTL-32]])."""

    # `validate_by_name` also teaches the env source the bare FIELD NAME as a second lookup, so
    # every alias below silently gained an un-namespaced twin (a field named `address` would
    # answer to whatever $ADDRESS another program in the pod exports). `env_prefix` redirects that fallback onto the
    # namespace the aliases already declare; an explicit alias bypasses it, so the
    # deliberately-bare ones (RASK_SIGNING_IDENTITY) still land.
    # See tests/unit/test_settings_env_namespace.py.
    model_config = SettingsConfigDict(validate_by_name=True, validate_by_alias=True, env_prefix="LANCE_", alias_generator=env_alias("LANCE"), extra="ignore")

    #: The bus this process is named and the user it connects to it as (`lakehouse.events.bus`), read with the rest of the
    #: settings, so the connection the lifespan opens is the one the emission checks below were made about.
    bus: BusSettings = Field(default_factory=BusSettings)

    # Catalog
    impl: str = Field(default="dir", alias="LANCE_REST_IMPL")
    #: The path prefix the platform's Gateway publishes the catalog under and forwards unrewritten (the chart's
    #: `rask.catalogPublicPrefix`, `/api/catalog`), which the catalog strips itself from the bytes its client sent
    #: (`catalog.api.path_reading`, [[LH-526]]). A route rewriting the prefix instead rebuilds the path from its decoded
    #: form, so the `%2B` and `%2F` a name is judged by reach the catalog as `+` and `/` (measured on Traefik 3.7.8, whose
    #: URLRewrite sets `RawPath` from `EscapedPath()`). Empty, nothing is stripped: an in-cluster caller sends no prefix.
    public_path_prefix: str = Field(default="", pattern=r"^(/[^/]+)*$", alias="LANCE_PUBLIC_PATH_PREFIX")
    #: OFF by default. It defaulted to True and NO deployment path ever set it — `grep -rn DOCS
    #: chart/ .docker/ scripts/` matched nothing — so the flag documented a choice nobody was making
    #: and the schemas shipped openly. A security default every deployment must remember to disable is
    #: one nobody disables. Turn it on per-environment (the chart's dev values do).
    docs_enabled: bool = Field(default=False, alias="LANCE_REST_DOCS")
    # WHERE AN EXTERNAL BLOB POINTER MAY LEAD, AND FOR WHOM ([[LH-209]], [[LH-410]]). A blob-v2 column may hold
    # ``Blob.from_uri`` pointers at objects outside the table, which the blob door then reads with the catalog's own
    # identity and network position, so a pointer a creator chooses freely is a server-side read of whatever the
    # catalog can reach: there is no setting that admits one. Each key is an approved base URI and its value the
    # warehouses whose tables may register a base inside it, so an external source approved for one tenant is not one
    # every creator may point at. A create that names an external base (the door's ``external_blob_base`` parameter)
    # registers that ONE base, and only when it lies inside an entry approved for the table's warehouse and outside
    # every governed root and bucket (``table_bases.requested_external_blob_base``); a create that names none
    # registers none. Empty approves no base. Managed and inline blobs (bytes in) always work.
    external_blob_bases: dict[str, list[str]] = Field(default_factory=dict, alias="LANCE_EXTERNAL_BLOB_BASES")

    @field_validator("external_blob_bases")
    @classmethod
    def _each_base_names_its_warehouses(cls, bases: dict[str, list[str]]) -> dict[str, list[str]]:
        unscoped = sorted(base for base, warehouses in bases.items() if not base.strip() or not warehouses or not all(w.strip() for w in warehouses))
        if unscoped:
            raise ValueError(f"LANCE_EXTERNAL_BLOB_BASES: each approved base names the warehouses it is approved for, and {unscoped} name none")
        return {base.strip(): [w.strip() for w in warehouses] for base, warehouses in bases.items()}

    @property
    def external_blob_base_list(self) -> list[str]:
        """Every approved external blob base, whichever warehouse it is approved for: what no registration may overlap."""
        return list(self.external_blob_bases)

    def external_blob_bases_for(self, warehouse: str) -> list[str]:
        """The external blob bases approved for tables of ``warehouse``."""
        return [base for base, warehouses in self.external_blob_bases.items() if warehouse in warehouses]

    # #3-B Lance multi-base DATA distribution: a comma-separated ALLOWLIST of approved data-base URIs a
    # create may spread its fragments across (the Uber pattern — one table's data round-robins over N
    # buckets, manifest stays in the primary root, reads fan out). A per-request ``data_base`` MUST be on
    # this list — a caller can never point a base at an arbitrary bucket (data-exfil / rogue-write door).
    # Empty (default) = the feature is off and every create is byte-identical to today.
    # A table registers its OWN directory beneath each base it names (`<base>/<directory>`,
    # `tables.creation.table_data_bases`), and a vend grants that directory and never the base ([[LH-252]]).
    # Every base here is on the catalog's own store and part of its tables' storage, reached under the catalog's own
    # identity as a table root is ([[LH-286]]).
    multibase_data_bases: str = Field(default="", alias="LANCE_MULTIBASE_DATA_BASES")

    @property
    def multibase_data_base_list(self) -> list[str]:
        """The approved multi-base data-distribution base URIs (parsed from the comma-separated allowlist)."""
        return [b.strip() for b in self.multibase_data_bases.split(",") if b.strip()]

    # #75 drop→undrop grace: how long a dropped table stays recoverable in `_trash/`. Stamped onto the
    # record AT DROP TIME (never read at expiry), so shortening this can't retroactively destroy a
    # window a user is still inside.
    #
    # DEFAULT 0 = OFF, and that is a deliberate choice rather than timidity. With a grace period a
    # drop DEREGISTERS instead of deleting, which silently changes what `drop_table` means for every
    # existing caller and diverges from the spec's own "drop removes the data". A deployment opts in
    # to recoverable drops; it is never opted in for them by an upgrade. Set it (7 is the sensible
    # value) on any estate where a fat-fingered drop costs harvested page images. Days, a fraction
    # allowed.
    trash_grace_days: float = Field(default=0, ge=0, le=365, alias="LANCE_TRASH_GRACE_DAYS")
    # Buckets NO warehouse may ever claim, beyond the always-reserved catalog root/registry buckets (audit
    # 2026-07-23: a project admin could register a warehouse over a SHARED platform bucket, and a later
    # project-policy set would then govern every tenant's datasets in it). The chart populates this from the
    # platform's own buckets (`objectStore.buckets`, `lance.platformBuckets`); comma-separated, empty = only the
    # root/registry buckets are reserved.
    reserved_buckets: str = Field(default="", alias="LANCE_RESERVED_BUCKETS")

    @property
    def reserved_bucket_set(self) -> frozenset[str]:
        """Bucket names no warehouse may claim: the shared catalog root, the registry/control bucket, every
        approved multi-base data bucket, and the platform's own buckets (``LANCE_RESERVED_BUCKETS``).
        Platform-owned storage is reserved regardless of zoning: a multibase data bucket is exactly as
        claimable-looking as the shared root, and a warehouse over any of them would hand one project
        governance of every tenant's data there. Non-s3 roots (local dev/test ``file://`` registries)
        contribute nothing, since there is no bucket to reserve."""
        named = {b.strip() for b in self.reserved_buckets.split(",") if b.strip()}
        for uri in (self.root, self.registry_root, *self.multibase_data_base_list):
            if on_s3(uri) and (bucket := split_s3_uri(uri)[0]):
                named.add(bucket)
        return frozenset(named)

    # OIDC authentication + OpenFGA authorization (both opt-in, both inherited from
    # `GovernedAuthSettings`). The app finds the store (or the pinned `RASK_FGA_STORE_ID`) at startup and
    # checks against the model its own image carries, writing that model when the store lacks it.

    # Compliance audit trail (#41): emit a structured event on the dedicated `lance.audit` logger for every
    # security-relevant action — authn success/failure, authz allow/deny, credential vending — carrying
    # who/what/resource/outcome. Default on so a governed deployment records an audit trail out of the box;
    # set false to silence the stream. The events only carry a real subject when OIDC is on.
    audit_enabled: bool = Field(default=True, alias="RASK_AUDIT_ENABLED")

    # Max request-body size (bytes) accepted on any route. The Arrow-IPC write endpoints buffer the whole
    # body in memory, so an unbounded POST (e.g. a multi-GB media blob pushed through the catalog instead of
    # the direct storage/vending path) OOMs the worker. The body-limit middleware rejects oversized bodies
    # with 413 BEFORE buffering, steering large payloads to the direct-write path (claim-check). Default
    # 256 MiB — generous for tabular batches + small inline blobs, bounded well under a worker's memory.
    max_body_bytes: int = Field(default=256 * 1024 * 1024, ge=1, alias="LANCE_MAX_BODY_BYTES")
    #: The cap on every other route's body ([[LH-606]]): a JSON body is read and parsed on the serving loop at whatever
    #: size it is admitted, so only the bulk Arrow writes take ``max_body_bytes``. 8 MiB is lineage's cap on an event.
    #: Held to ``max_body_bytes`` where that is the smaller (:attr:`json_body_cap`).
    max_json_body_bytes: int = Field(default=8 * 1024 * 1024, ge=1, alias="LANCE_MAX_JSON_BODY_BYTES")

    # Load-shedding: cap CONCURRENT in-flight Arrow-IPC writes. Each buffers up to max_body_bytes, so N
    # concurrent = N × 256MiB — an OOM the memory tier only partly bounds. Over the cap → 429 (THROTTLING),
    # shed before the body is buffered. Generous default (rarely trips); 0 disables it entirely.
    max_concurrent_writes: int = Field(default=16, ge=0, alias="LANCE_MAX_CONCURRENT_WRITES")

    # A request with no answer begun after this long is answered 503 while its door runs on to its end
    # (`lakehouse.service_app.deadline`). Five times the longest catalog request measured over two weeks of the estate's traces
    # (2026-10-29..11-12: a warehouse cascade delete, 50.9 s; an insert waiting its commit turn, 46 s), so it answers a
    # hang, never a door that is working.
    request_deadline_seconds: float = Field(default=300.0, gt=0, alias="LANCE_REQUEST_DEADLINE_SECONDS")
    #: The port the catalog answers `/livez` and `/readyz` on from a thread of their own (`lakehouse.process.probe_server`),
    #: so a probe does not wait behind a burst of requests; unset, they are answered on the serving port alone.
    probes_port: int | None = Field(default=None, ge=1, le=65535, alias="LANCE_PROBES_PORT")
    #: The most threads the catalog's blocking calls (a store read, a Lance commit, a sync door) run on at once
    #: (`lakehouse.service_app.thread_pool`). Every thread shares the interpreter with the serving loop, so a larger pool
    #: runs no more Python at once and makes the loop wait longer for its turn; unset, anyio's own bound of 40 holds.
    #: The writes admitted at once and the threads that may wait for a commit turn together stay below it
    #: (:meth:`_writers_leave_threads_for_readers`).
    request_threads: int | None = Field(default=None, ge=1, le=256, alias="LANCE_REQUEST_THREADS")

    #: How long an `Idempotency-Key`'s record outlives its last write before maintenance's daily scan asks for it to go
    #: (`catalog.services.idempotency_records.reclaim`, [[LH-576]]): a retry inside it is answered from the record, one after it runs as
    #: a new request. At least an hour, far above a claim's lease and the request deadline, so no record a door may still
    #: be acting on goes.
    idempotency_lifetime_seconds: int = Field(default=86_400, ge=3_600, alias="LANCE_IDEMPOTENCY_LIFETIME_SECONDS")

    @property
    def json_body_cap(self) -> int:
        """The cap every route but the bulk writes is held to: ``max_json_body_bytes``, and never more than the bulk
        ceiling, so an estate that lowers ``max_body_bytes`` beneath it lowers both."""
        return min(self.max_json_body_bytes, self.max_body_bytes)

    @model_validator(mode="after")
    def _writers_leave_threads_for_readers(self) -> Self:
        """Refuse a thread pool the catalog's writers could hold whole. An admitted bulk write holds one request thread
        while it commits (`max_concurrent_writes`), and a door's commit waiting for its ref's turn sleeps in another
        (`lakehouse.records.commit_turns.THREAD_WAITERS`), so both together stay below the pool and a read always finds a
        thread; with the shed off (0) the writes are unbounded, which no pool this catalog bounds itself can hold."""
        if self.request_threads is None:
            return self
        if not self.max_concurrent_writes:
            raise ValueError("LANCE_MAX_CONCURRENT_WRITES=0 admits every write at once, so LANCE_REQUEST_THREADS cannot keep a thread for reads; set a cap")
        writers = self.max_concurrent_writes + commit_turns.THREAD_WAITERS
        if writers >= self.request_threads:
            raise ValueError(
                f"LANCE_MAX_CONCURRENT_WRITES ({self.max_concurrent_writes}) and the {commit_turns.THREAD_WAITERS} threads that may wait for a commit "
                f"turn must stay below LANCE_REQUEST_THREADS ({self.request_threads}), or writers hold every thread and reads wait"
            )
        return self

    @model_validator(mode="after")
    def _validate_provenance_namespace(self) -> Self:
        """The provenance namespace is served from the estate's own root, so its name begins with the estate's warehouse."""
        inside = f"{self.estate_warehouse}{CATALOG_DELIMITER}"
        if self.provenance_namespace and not (self.provenance_namespace.startswith(inside) and len(self.provenance_namespace) > len(inside)):
            raise ValueError(
                f"LANCE_PROVENANCE_NAMESPACE={self.provenance_namespace!r} is not a namespace of the estate's own warehouse: name it {inside}<namespace>"
            )
        return self

    @model_validator(mode="after")
    def _validate_lineage(self) -> Self:
        """Fail fast on emission switched on with nowhere to send: it would run as the no-op, every change unannounced
        and nothing counted. The auth invariants are the shared mixin's."""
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
        """Fail fast on a KMS key no vended session could be granted ([[LH-262]]).

        A vend that tells its writer to encrypt with KMS must grant the key's use in the session policy, or every
        SSE-KMS write and read through the credential is refused, and a policy grants a key only by its key ARN.
        """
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
        """Fail closed on a store identity that is absent, doubled, or would send the token to the public AWS STS.

        The two refusals every lakehouse service shares are `require_one_store_identity`'s. A web-identity vend
        exchanges the catalog's own token, so it needs one. With no token, the lifespan refuses a half pair, a pair
        nobody acknowledged, and any pair where the chart named a secret store
        (`lakehouse.storage.store_session.require_env_pair`).
        """
        if self.vending_mode == "web_identity" and self.s3_web_identity_token_file is None:
            raise ValueError("LANCE_VENDING_MODE=web_identity exchanges the catalog's own token: set LANCE_S3_WEB_IDENTITY_TOKEN_FILE")
        require_one_store_identity(self.web_identity, env_pair=self.env_pair, prefix="LANCE")
        return self

    @model_validator(mode="after")
    def _validate_outbox_prefixes(self) -> Self:
        """Refuse to boot with the two lanes sharing one outbox prefix.

        Not a tidiness rule. `lineage/api/relay.py` drains the lineage prefix by parsing every
        staged object as an OpenLineage `RunEvent`; a `CatalogControlEvent` cannot validate, so that
        drain classifies it POISON and DELETES it. Sharing the prefix therefore does not give the
        control lane a relay — it hands the control lane's only durable copy to something that destroys
        it, which is strictly worse than staging nowhere. Fail loudly at boot rather than lose a
        control event per outage in a log nobody reads.
        """
        if self.control_outbox_uri and self.control_outbox_uri.rstrip("/") == self.lineage_outbox_uri.rstrip("/"):
            raise ValueError(
                f"LANCE_CONTROL_OUTBOX_URI must not equal LANCE_LINEAGE_OUTBOX_URI ({self.control_outbox_uri!r}): "
                "the lineage relay parses every object in its prefix as an OpenLineage RunEvent and DELETES "
                "what it cannot parse, so a shared prefix destroys the staged control events instead of relaying them"
            )
        return self


@lru_cache
def get_settings() -> Settings:
    """Return the process-wide cached settings instance."""
    return Settings()  # required fields are read from the environment


@lru_cache
def _session_caps() -> LanceSessionCaps:
    """The cache ceilings, read from the environment ONCE.

    CACHED FOR THE SAME REASON `get_settings` IS, and the omission was measurable: a `BaseSettings`
    constructor re-reads and re-validates the environment on every call, and `shared_lance_session` runs
    on every Lance open — which in the catalog is per request. Measured 2026-09-16 at **80.4 us per
    construction against ~0 us for the cached settings**, so leaving it uncached put an environment scan
    on the open path that the model it replaced had never had."""
    return LanceSessionCaps()


def shared_lance_session() -> lance.Session:
    """The process-wide bounded Lance session every catalog open threads ([[LH-096]]).

    THE CATALOG OPENS PER REQUEST, which is what makes this worth more here than anywhere else: a bare
    `lance.dataset(uri)` takes Lance's default 1 GiB metadata + 6 GiB index ceilings, serves one request
    and throws the cache away with the handle. Inside a 512 Mi pod that is both a cache that never warms
    and a set of caps that describe a container the process is not running in. `rask-maintenance` was
    OOMKilled (exit 137) on 2026-09-10 before it clamped, which is why this is the shape it already uses.

    NOT A HANDLE CACHE. Caching a DATASET pins a version; a `Session`'s keys carry `(uri, version, etag)`,
    so a compaction writes NEW keys and a new version is never served stale. An OLD version is: measured
    on pylance 12.0.0, a version this session has read, whose manifest cleanup kept, keeps answering
    after cleanup deletes its data file, which is why a read that must see storage opens on
    `lakehouse.lancekit.lance_session.fresh_session` instead.
    `lakehouse.lancekit.lance_session` records its thread-safety under concurrent opens.

    ONE OBJECT per cap pair: `lance_session` is `@cache`d on its arguments, so every caller here gets
    the same session and the opens actually share a cache rather than each minting one.
    """
    from lakehouse.lancekit.lance_session import lance_session

    return lance_session(*_affordable_caps())


def _affordable_caps() -> tuple[int, int]:
    """The configured cache caps, clamped from the cgroup rather than by lowering the defaults, so they
    track the pod's real limit instead of a literal somebody has to remember to change."""
    from lakehouse.lancekit.lance_session import affordable_cache_bytes

    caps = _session_caps()
    return affordable_cache_bytes(caps.lance_metadata_cache_mb << 20, caps.lance_index_cache_mb << 20)
