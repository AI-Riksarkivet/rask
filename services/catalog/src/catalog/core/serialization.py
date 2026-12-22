"""Turns a backend answer into a JSON-able value, for the doors that declare no response model."""


def dump(obj: object) -> object:
    """`obj` as a JSON-able value, by its `to_dict()` or `model_dump()` when it has one; `None` is `{}`."""
    if obj is None:
        return {}
    if isinstance(obj, (dict, list, str, int, float, bool)):
        return obj
    to_dict = getattr(obj, "to_dict", None)
    if callable(to_dict):
        return to_dict()
    model_dump = getattr(obj, "model_dump", None)
    if callable(model_dump):
        return model_dump(by_alias=True, exclude_none=True)
    return obj
