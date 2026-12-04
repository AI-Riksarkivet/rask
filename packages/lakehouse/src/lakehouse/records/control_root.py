"""Where the records the object store keeps for the catalog live: the control root, and the credential that reaches it."""

from pydantic import BaseModel, Field

from lakehouse.storage.options import StorageOptions


__all__ = ["ControlRoot"]


class ControlRoot(BaseModel):
    """The control root and the options that reach it: a table's commit turns, history fences, file identities and
    commit records are kept there, by the table's uuid."""

    control_root: str
    storage_options: StorageOptions = Field(default_factory=StorageOptions)
