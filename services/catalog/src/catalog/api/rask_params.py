"""Query parameters rask adds to operations of the Lance Namespace spec.

They are accepted and left out of the served OpenAPI, where a spec client could not tell an extension from a newer
version of the spec.
"""

from typing import Annotated

from fastapi import Query


#: A boolean switch, such as `force` or `purge`.
RaskFlag = Annotated[bool, Query(include_in_schema=False)]

#: Approved buckets to spread a table's fragments across.
RaskDataBase = Annotated[list[str], Query(include_in_schema=False)]

#: The external blob base a create asks to register, which the catalog judges against `LANCE_EXTERNAL_BLOB_BASES`.
RaskExternalBlobBase = Annotated[str | None, Query(include_in_schema=False)]
