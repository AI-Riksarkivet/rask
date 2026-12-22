"""The catalog's control root on the object store, and the credential that reaches it."""

from pydantic import BaseModel, Field

from lakehouse.storage.options import StorageOptions


__all__ = ["ControlRoot"]


class ControlRoot(BaseModel):
    """The root of the estate's own warehouse, which no registered location may equal or contain, and its options."""

    control_root: str
    storage_options: StorageOptions = Field(default_factory=StorageOptions)
