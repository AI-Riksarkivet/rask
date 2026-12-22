"""The two places where the objects of a table can be: at its location decoded, and at its location as it is written.

`describe_table` answers a location in which the table's name is percent-encoded. pylance decodes each segment once and
keeps the dataset there, but the `dir` namespace writes the table's reservation marker under the location as written
(pylance 13.0.0). The two are the same place for a name that needs no escaping.
"""

from lakehouse.lancekit.base_refs import decoded_path, normalise, store_of
from lakehouse.storage.options import StorageOptions
from lakehouse.storage.stored_objects import StoredObject, list_under


def spellings(location: str) -> tuple[str, str]:
    """The place of the dataset, then the place of its reservation marker. A `file://` location becomes a local path."""
    scheme = store_of(location)
    if scheme == "file":
        return f"/{decoded_path(location)}", f"/{normalise(location)}"
    return f"{scheme}://{decoded_path(location)}", f"{scheme}://{normalise(location)}"


def store_place(location: str) -> str:
    """Where the store keeps the dataset that pylance opens at `location`, for the functions of `lakehouse.storage`.

    Never pass it a place it returned: the location would be decoded twice, and `a%2541` would end as `aA`.
    """
    return spellings(location)[0]


def objects_at(location: str, storage_options: StorageOptions) -> list[StoredObject]:
    """Every object of the table, in both of its places. Blocks while the store answers."""
    found = {stored.path: stored for place in dict.fromkeys(spellings(location)) for stored in list_under(place, storage_options)}
    return list(found.values())


__all__ = [
    "objects_at",
    "spellings",
    "store_place",
]
