"""Building a Lance filter without letting a value be read as SQL."""

from string.templatelib import Interpolation, Template


__all__ = [
    "lance_filter",
]


def lance_filter(template: Template) -> str:
    """The filter that the t-string `template` spells, each interpolated value written as a SQL literal.

    A `str` is quoted, an `int` is its digits, and a list or tuple of strings is the contents of an `IN` list. Write a
    column, function or type in the template's own text.

    Raises:
        TypeError: A value of any other type, `bool` included, or a list that holds one.
        ValueError: An interpolation with a conversion or a format spec, or an empty list.
    """
    return "".join(part if isinstance(part, str) else _literal(part) for part in template)


def _literal(part: Interpolation[object]) -> str:
    named = f"{{{part.expression}}}"
    if part.conversion is not None or part.format_spec:
        raise ValueError(f"a filter value takes no conversion or format spec: {named}")
    match part.value:
        case bool():
            raise TypeError(f"a filter value is a str, an int or a list of str, not a bool: {named}")
        case str() as text:
            return _sql_literal(text)
        case int() as number:
            return str(number)
        case list() | tuple() as values:
            if not values:
                raise ValueError(f"an IN list names at least one value: {named}")
            if not all(isinstance(value, str) for value in values):
                raise TypeError(f"an IN list holds strings only: {named}")
            return ", ".join(_sql_literal(value) for value in values)
        case other:
            raise TypeError(f"a filter value is a str, an int or a list of str, not {type(other).__name__}: {named}")


def _sql_literal(value: str) -> str:
    """`value` in quotes, each quote doubled. That is enough: a backslash escapes nothing in a Lance filter (14.0.3)."""
    return "'" + value.replace("'", "''") + "'"
