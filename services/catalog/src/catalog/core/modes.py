"""The closed sets of `mode` and `behavior` values the spec defines, each parsed into an enum.

An unknown value is refused 400, never read as the default: a typo in a create or a drop would otherwise be answered as a
success of something the caller did not ask for. An absent or empty value is the spec's default. Both the PascalCase and
the snake_case spelling are accepted, case-insensitively (`lance_docs/ns_catalog/spec.yaml`).
"""

from enum import StrEnum

from lance_namespace import InvalidInputError


def _pascal(member: StrEnum) -> str:
    """The spec's PascalCase spelling of `member` (`exist_ok` is `ExistOk`)."""
    return "".join(word.capitalize() for word in member.value.split("_"))


def _parse_closed[E: StrEnum](vocabulary: type[E], raw: str | None, *, default: E, field: str) -> E:
    """The member of `vocabulary` that `raw` spells, or `default` when `raw` is absent or empty.

    Raises:
        InvalidInputError: `raw` spells no member.
    """
    if raw is None or raw == "":
        return default
    folded = raw.lower()
    for member in vocabulary:
        if folded in (member.value, member.value.replace("_", "")):
            return member
    valid = ", ".join(f"'{_pascal(member)}'" for member in vocabulary)
    raise InvalidInputError(f"unrecognised {field} {raw!r}: valid values are {valid} (case insensitive, PascalCase or snake_case)")


class CreateMode(StrEnum):
    """How a table or namespace create treats an id already in use.

    `CREATE` conflicts, `OVERWRITE` replaces the object, `EXIST_OK` keeps it untouched.
    """

    CREATE = "create"
    OVERWRITE = "overwrite"
    EXIST_OK = "exist_ok"

    @classmethod
    def parse(cls, raw: str | None) -> CreateMode:
        """The mode `raw` spells, `CREATE` when absent. An already parsed mode passes through.

        Raises:
            InvalidInputError: `raw` is none of Create, ExistOk, Overwrite.
        """
        return _parse_closed(cls, raw, default=cls.CREATE, field="create mode")


class RegisterMode(StrEnum):
    """How a table register treats an id already registered: `CREATE` answers 409, `OVERWRITE` replaces the registration.

    The spec gives this door no `ExistOk`.
    """

    CREATE = "create"
    OVERWRITE = "overwrite"

    @classmethod
    def parse(cls, raw: str | None) -> RegisterMode:
        """The mode `raw` spells, `CREATE` when absent.

        Raises:
            InvalidInputError: `raw` is neither Create nor Overwrite.
        """
        return _parse_closed(cls, raw, default=cls.CREATE, field="register mode")


class InsertMode(StrEnum):
    """What an insert does with the rows already in the table: `APPEND` keeps them, `OVERWRITE` replaces them.

    The values are pylance's own write modes, and are passed to it as they are.
    """

    APPEND = "append"
    OVERWRITE = "overwrite"

    @classmethod
    def parse(cls, raw: str | None) -> InsertMode:
        """The mode `raw` spells, `APPEND` when absent.

        Raises:
            InvalidInputError: `raw` is neither Append nor Overwrite.
        """
        return _parse_closed(cls, raw, default=cls.APPEND, field="insert mode")


class DropMode(StrEnum):
    """What `drop_namespace` answers when the namespace does not exist: `FAIL` refuses, `SKIP` succeeds.

    `DropBehavior` decides what happens to the contents of one that does.
    """

    FAIL = "fail"
    SKIP = "skip"

    @classmethod
    def parse(cls, raw: str | None) -> DropMode:
        """The mode `raw` spells, `FAIL` when absent.

        Raises:
            InvalidInputError: `raw` is neither Fail nor Skip.
        """
        return _parse_closed(cls, raw, default=cls.FAIL, field="drop mode")


class DropBehavior(StrEnum):
    """What `drop_namespace` does with the contents: `RESTRICT` refuses a non-empty namespace, `CASCADE` drops them too."""

    RESTRICT = "restrict"
    CASCADE = "cascade"

    @classmethod
    def parse(cls, raw: str | None) -> DropBehavior:
        """The behavior `raw` spells, `RESTRICT` when absent.

        Raises:
            InvalidInputError: `raw` is neither Restrict nor Cascade.
        """
        return _parse_closed(cls, raw, default=cls.RESTRICT, field="drop behavior")
