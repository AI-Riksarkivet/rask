"""Table properties and config keys no catalog door accepts.

The catalog stores Lance tables and no other format, ever. It also refuses the keys that would let a writer steer Lance
past the catalog: `lance.auto_cleanup.*` deletes versions inside a commit, past every hold; `lance.compaction.*` overrides
the compaction maintenance plans; and two keys lock a table to a Lance feature the catalog does not serve.
"""

from collections.abc import Iterable

from lance_namespace import InvalidInputError, UnsupportedOperationError

from catalog.core.provenance_guard import metadata_text
from lakehouse.lancekit import auto_cleanup


#: The prefix of the config keys Lance plans a compaction from (`lance_docs/lance/format/table/table_config.md`). The whole
#: prefix is refused, so a key a later Lance adds is refused too.
COMPACTION_CONFIG_PREFIX = "lance.compaction."

#: Keys that turn on a Lance feature no later commit can turn off: Managed Blobs, as schema metadata, and row lineage
#: spill, as config. The feature sets a flag every reader and maintenance pass here refuses.
FLAG_LOCKING_KEYS = frozenset({"lance.blob.managed", "lance.row_lineage.spill"})


def flag_locking_keys(keys: Iterable[str | bytes]) -> list[str]:
    """The keys among `keys` that would lock the table to a feature flag, sorted."""
    return sorted(text for text in map(metadata_text, keys) if text in FLAG_LOCKING_KEYS)


def refuse_flag_locking_keys(keys: Iterable[str | bytes], *, door: str) -> None:
    """Refuse `keys` that would lock the table to a feature flag no later commit clears.

    Raises:
        InvalidInputError: One of `keys` is in `FLAG_LOCKING_KEYS`.
    """
    if locking := flag_locking_keys(keys):
        raise InvalidInputError(
            f"{door}: {locking} turn on a Lance feature this catalog does not serve, which no later commit turns off: a newer "
            "Lance stamps its feature flag, and every reader and maintainer here refuses the table from then on"
        )


def refuse_properties_kept_nowhere(properties: object, *, door: str) -> None:
    """Refuse table `properties` at a door that commits nothing, so has nowhere to keep them.

    A create keeps them in the table's schema metadata, with the data's own commit.

    Raises:
        UnsupportedOperationError: `properties` names a key.
    """
    if isinstance(properties, dict) and properties:
        raise UnsupportedOperationError(
            f"{door}: table properties {sorted(properties)} cannot be kept: this catalog keeps a create's on the table's schema "
            "metadata and this door commits nothing to carry them; set them with schema_metadata/update"
        )


#: Why no door serves a MemWAL, worded to follow a refusal's own subject.
MEM_WAL_NOT_SERVED = (
    "a MemWAL (the __lance_mem_wal system index) is not served here: its shards write their logs and flushed tables under "
    "a MemWAL directory at the table's root, which no credential this catalog vends may write, and nothing here would reclaim them"
)


def compaction_config_keys(keys: Iterable[str]) -> list[str]:
    """The `lance.compaction.*` keys among `keys`, sorted."""
    return sorted(key for key in keys if key.startswith(COMPACTION_CONFIG_PREFIX))


#: Properties by which clients of other table formats choose a file format.
FORMAT_KEYS = ("write.format.default", "data_source_format")


def reject_unsupported_properties(properties: object) -> None:
    """Refuse `properties` that ask for a non-Lance format or hold a key this module refuses.

    Anything but a dict passes: some doors hand over a raw body field, whose shape is checked elsewhere.

    Raises:
        InvalidInputError: A property is not accepted; the message names it.
    """
    if not isinstance(properties, dict):
        return
    for key in FORMAT_KEYS:
        requested = properties.get(key)
        if requested is not None and str(requested).lower() != "lance":
            raise InvalidInputError(
                f"file format {requested!r} ({key}) is not supported — this catalog stores Lance only; format-selecting properties are not silently ignored"
            )
    if armed := auto_cleanup.armed_keys(properties):
        raise InvalidInputError(
            f"properties {armed} are not accepted: Lance's commit-path auto-cleanup deletes versions past every legal hold, "
            "so version reclamation belongs to maintenance and its retention policy alone"
        )
    if steering := compaction_config_keys(properties):
        raise InvalidInputError(
            f"properties {steering} are not accepted: a table's compaction is planned from its maintenance policy alone "
            "(POST /management/v1/table/{id}/policy/set), never from Lance's lance.compaction.* config"
        )
    refuse_flag_locking_keys(properties, door="properties")
