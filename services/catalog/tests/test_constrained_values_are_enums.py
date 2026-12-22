"""Each closed vocabulary a door parses: every spelling the spec admits, the spec's default, and the refusals."""

from collections.abc import Callable
from enum import StrEnum
from typing import Final

import pytest
from lance_namespace import ErrorCode, InvalidInputError

from catalog.core.modes import CreateMode, DropBehavior, DropMode, InsertMode, RegisterMode


#: Each closed vocabulary with its parser: `StrEnum` itself declares no `parse` to type against.
_PARSERS: Final[frozendict[type[StrEnum], Callable[[str | None], StrEnum]]] = frozendict(
    {
        CreateMode: CreateMode.parse,
        RegisterMode: RegisterMode.parse,
        InsertMode: InsertMode.parse,
        DropMode: DropMode.parse,
        DropBehavior: DropBehavior.parse,
    }
)


def _pascal(member: StrEnum) -> str:
    return "".join(word.capitalize() for word in member.value.split("_"))


@pytest.mark.parametrize("vocabulary", [CreateMode, RegisterMode, InsertMode, DropBehavior], ids=lambda v: v.__name__)
def test_each_member_parses_from_both_spellings_in_any_case(vocabulary: type[StrEnum]) -> None:
    parse = _PARSERS[vocabulary]
    for member in vocabulary:
        for spelling in (member.value, member.value.upper(), _pascal(member), _pascal(member).lower()):
            assert parse(spelling) is member, f"{vocabulary.__name__}.parse({spelling!r})"


@pytest.mark.parametrize(
    ("vocabulary", "default"),
    [
        (CreateMode, CreateMode.CREATE),
        (RegisterMode, RegisterMode.CREATE),
        (InsertMode, InsertMode.APPEND),
        (DropBehavior, DropBehavior.RESTRICT),
    ],
    ids=lambda v: getattr(v, "__name__", str(v)),
)
@pytest.mark.parametrize("absent", [""], ids=["blank"])
def test_an_absent_value_is_the_spec_default(vocabulary: type[StrEnum], default: StrEnum, absent: str | None) -> None:
    """An empty query parameter arrives as a blank string."""
    assert _PARSERS[vocabulary](absent) is default


@pytest.mark.parametrize(
    ("vocabulary", "raw"),
    [
        pytest.param(CreateMode, "Overwrit", id="create-typo"),
        pytest.param(CreateMode, " create", id="create-padded"),
        pytest.param(RegisterMode, "ExistOk", id="register-create-only-word"),
        pytest.param(InsertMode, "create", id="insert-pylance-only-word"),
        pytest.param(DropMode, "PURGE", id="drop-query-param-in-the-body"),
        pytest.param(DropBehavior, "Cascde", id="behavior-typo"),
    ],
)
def test_a_value_outside_the_vocabulary_is_invalid_input_naming_it(vocabulary: type[StrEnum], raw: str) -> None:
    """An unknown value is never read as the default. The message also lists every value the set accepts."""
    with pytest.raises(InvalidInputError) as refused:
        _PARSERS[vocabulary](raw)

    assert refused.value.code == ErrorCode.INVALID_INPUT
    message = str(refused.value)
    assert repr(raw) in message, f"the refusal must name the value it refused: {message}"
    missing = [_pascal(member) for member in vocabulary if _pascal(member) not in message]
    assert not missing, f"the refusal must list every valid value, missing {missing}: {message}"
