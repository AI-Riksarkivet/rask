"""The bodies of the doors that query a table, refused when they hold something the door would leave out of its answer.

The spec's generated models drop a field they do not know, and Lance reads one of two rival options and drops the other,
so a caller would be answered 200 for another question than the one sent (pylance 15.0.0).
"""

from collections.abc import Callable, Iterator
from typing import Annotated, Final

from lance_namespace import AnalyzeTableQueryPlanRequest, CountTableRowsRequest, ExplainTableQueryPlanRequest, InvalidInputError, QueryTableRequest
from lance_namespace_urllib3_client.models import FtsQuery
from pydantic import AfterValidator, BaseModel, BeforeValidator, ValidationError

from catalog.core.query_bounds import DEFAULT_VECTOR_COLUMN


__all__ = ["AnalyzeBody", "CountBody", "ExplainBody", "QueryBody", "columns_named"]


def _every_field_known(model: type[BaseModel]) -> Callable[[object], object]:
    """A validator that refuses a field `model` or a model inside it does not define, and leaves every other check to it."""

    def refuse_an_unknown_field(body: object) -> object:
        if not isinstance(body, dict):
            return body
        try:
            model.model_validate(body, extra="forbid")
        except ValidationError as exc:
            unknown = [".".join(map(str, error["loc"])) for error in exc.errors() if error["type"] == "extra_forbidden"]
            if unknown:
                raise InvalidInputError(
                    f"this door reads no field {', '.join(map(repr, sorted(unknown)))}; send only the fields the operation defines"
                ) from exc
        return body

    return refuse_an_unknown_field


#: The kinds of text query, of which one query holds exactly one.
_TEXT_QUERY_KINDS: Final = ("match", "phrase", "boost", "multi_match", "boolean")


def _require_one_of(options: BaseModel | None, names: tuple[str, ...], *, within: str) -> None:
    given = [name for name in names if getattr(options, name, None) is not None]
    if len(given) > 1:
        raise InvalidInputError(f"{within} holds {' and '.join(map(repr, given))}, and a query reads only one of them; send one")


def _text_queries(query: FtsQuery) -> Iterator[FtsQuery]:
    """`query` and every text query inside it, with no recursion, since the caller chooses how deep they nest."""
    waiting = [query]
    while waiting:
        found = waiting.pop()
        yield found
        if found.boost is not None:
            waiting += [found.boost.positive, found.boost.negative]
        if found.boolean is not None:
            waiting += [*found.boolean.must, *found.boolean.should, *found.boolean.must_not]


def columns_named(query: QueryTableRequest | AnalyzeTableQueryPlanRequest) -> list[str]:
    """The paths of the columns `query` names outside its expressions: to answer, to search by vector and to search as text."""
    named: list[str] = list((query.columns.column_names if query.columns else None) or [])
    if query.vector.single_vector or query.vector.multi_vector:
        named.append(query.vector_column or DEFAULT_VECTOR_COLUMN)
    text = query.full_text_query
    if text is not None and text.string_query is not None:
        named += text.string_query.columns or []
    if text is not None and text.structured_query is not None:
        for nested in _text_queries(text.structured_query.query):
            named += [part.column for part in (nested.match, nested.phrase) if part is not None and part.column]
            named += [match.column for match in (nested.multi_match.match_queries if nested.multi_match else ()) if match.column]
    return named


def _refuse_rival_options[Query: QueryTableRequest | AnalyzeTableQueryPlanRequest](query: Query) -> Query:
    """Refuse a query that holds two options of which Lance would read one."""
    _require_one_of(query.columns, ("column_names", "column_aliases"), within="columns")
    text = query.full_text_query
    _require_one_of(text, ("string_query", "structured_query"), within="full_text_query")
    if text is not None and text.structured_query is not None:
        for nested in _text_queries(text.structured_query.query):
            _require_one_of(nested, _TEXT_QUERY_KINDS, within="a text query")
    return query


def _refuse_rival_options_inside(body: ExplainTableQueryPlanRequest) -> ExplainTableQueryPlanRequest:
    _refuse_rival_options(body.query)
    return body


QueryBody = Annotated[QueryTableRequest, BeforeValidator(_every_field_known(QueryTableRequest)), AfterValidator(_refuse_rival_options)]
AnalyzeBody = Annotated[AnalyzeTableQueryPlanRequest, BeforeValidator(_every_field_known(AnalyzeTableQueryPlanRequest)), AfterValidator(_refuse_rival_options)]
ExplainBody = Annotated[
    ExplainTableQueryPlanRequest, BeforeValidator(_every_field_known(ExplainTableQueryPlanRequest)), AfterValidator(_refuse_rival_options_inside)
]
CountBody = Annotated[CountTableRowsRequest | None, BeforeValidator(_every_field_known(CountTableRowsRequest))]
