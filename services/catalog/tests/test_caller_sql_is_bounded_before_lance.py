"""`refuse_an_unbounded_expression` counts a caller's operators and casts: a long enough chain crashes Lance's process."""

from typing import cast

import pytest
from lance_namespace import InvalidInputError

from catalog.core.query_bounds import MAX_CALLER_SQL_NESTING, MAX_CALLER_SQL_OPERATORS, refuse_an_unbounded_expression


@pytest.mark.parametrize(
    "link",
    [
        pytest.param(" + 1", id="symbol"),
        pytest.param("::bigint", id="cast"),
        pytest.param(" IS NOT TRUE", id="postfix-keyword"),
        pytest.param(" OR v", id="connective"),
        pytest.param(" || '-- /*'", id="quoted-comment-openers"),
    ],
)
def test_the_bound_is_inclusive(link: str) -> None:
    refuse_an_unbounded_expression("v" + link * MAX_CALLER_SQL_OPERATORS, field="filter")

    with pytest.raises(InvalidInputError, match=f"filter holds {MAX_CALLER_SQL_OPERATORS + 1} operators and casts"):
        refuse_an_unbounded_expression("v" + link * (MAX_CALLER_SQL_OPERATORS + 1), field="filter")


@pytest.mark.parametrize(
    "text",
    [
        pytest.param("v = '" + " or " * 2_000 + "'", id="inside-a-string-literal"),
        pytest.param("id IN (" + ", ".join(str(-i) for i in range(200_000)) + ")", id="an-in-list"),
    ],
)
def test_text_that_is_not_structure_is_not_counted(text: str) -> None:
    refuse_an_unbounded_expression(text, field="filter")


@pytest.mark.parametrize("call", ["cast(", "not (", "abs(lower("])
def test_nested_calls_are_bounded_and_grouping_brackets_are_not(call: str) -> None:
    fits = MAX_CALLER_SQL_NESTING // call.count("(")
    siblings = " AND ".join(["(" * 20 + "NOT (id IN (1))" + ")" * 20] * 20)
    refuse_an_unbounded_expression(call * fits + "id" + ")" * MAX_CALLER_SQL_NESTING + f" AND {siblings}", field="filter")

    with pytest.raises(InvalidInputError, match=r"filter nests calls \d+ deep"):
        refuse_an_unbounded_expression(call * (fits + 1) + "id", field="filter")


@pytest.mark.parametrize("opener", ["-- ' \n", "/* ' */", "$$'$$"])
def test_text_a_quote_can_hide_operators_in_is_refused(opener: str) -> None:
    hidden = f"id {opener}" + " + 1" * (MAX_CALLER_SQL_OPERATORS + 1) + f" {opener} > 0"

    with pytest.raises(InvalidInputError, match=r"filter holds a comment or a \$ outside quotes"):
        refuse_an_unbounded_expression(hidden, field="filter")


def test_a_fragment_that_is_not_text_is_a_type_error() -> None:
    with pytest.raises(TypeError, match="filter must be a SQL string"):
        refuse_an_unbounded_expression(cast("str", 42), field="filter")
