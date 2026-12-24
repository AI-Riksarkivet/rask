"""Refuses a caller's SQL expression that could exhaust the process, before Lance sees it.

Lance plans an expression by recursion and evaluates it a batch of rows at a time, with a limit on neither. This module
reads the expression's words, never the data, so two things are not covered: a crafted value inside a data file a client
committed itself, and geometry text or JSON bytes held in a column that a function parses.

It does not know the types of the columns either, and a function that turns a list of one-byte items into text or into
wider items builds many times what it is given. So it answers two counts for each column, one for a list and one for a text,
and the door that opens the table picks by the column's type.
"""

import re
from collections import Counter
from collections.abc import Callable, Iterable, Sequence
from typing import Final

import numpy as np
from lance_namespace import InvalidInputError
from pydantic import BaseModel, ConfigDict


__all__ = [
    "MAX_CALLER_SQL_NESTING",
    "MAX_CALLER_SQL_OPERATORS",
    "MAX_COLUMN_COPIES",
    "MAX_OWN_BYTES",
    "Built",
    "LoneOperand",
    "lone_literal_or_column",
    "refuse_unbounded_expressions",
]


#: The most operators and casts in one expression. Lance plans a chain by recursing once per operator with no limit, and
#: the process ends with SIGSEGV: on pylance 15, at 353 chained `IS TRUE` and at 487 `LIKE` or `::` casts. An `IN (...)`
#: list of any length counts as one operator.
MAX_CALLER_SQL_OPERATORS: Final = 128
#: The most calls, casts and `NOT (...)` an expression may nest. Lance's parser tries each twice when the text does not
#: parse, so the cost multiplies per level: on pylance 15, `+ try_cast(not ` takes 0.1 s at 8 levels and over 10 s at 12.
MAX_CALLER_SQL_NESTING: Final = 8
#: The most brackets of any kind an expression may nest, which is also how deep this module recurses.
_MAX_BRACKETS: Final = 64
#: The most words, numbers, texts and signs in one expression; a list of literals counts as one.
_MAX_TOKENS: Final = 16_384

#: The most literals the expressions of one request may hold together, in lists or not. Planning 32,768 texts of 100
#: characters takes up to 131 MiB on pylance 15.0.0, and 65,536 of them up to 225 MiB.
_MAX_LITERALS: Final = 32_768
#: The most words, spaces and signs the expressions of one request may hold together outside quotes: planning as many
#: spaces takes up to 49 MiB on pylance 15.0.0.
_MAX_WORDS: Final = 262_144
#: The most characters outside quotes, looked at first because counting words reads the whole text.
_MAX_UNQUOTED: Final = 1_048_576
#: The most expressions in one request: adding 4,000 columns takes up to 123 MiB on pylance 15.0.0.
_MAX_EXPRESSIONS: Final = 4_096

#: The most bytes the expressions of one request may add to a row beside its own columns.
MAX_OWN_BYTES: Final = 65_536
#: The most copies of one column the expressions of a request may build, the column counted as a text, and the most times a
#: function over a list may multiply each element. It only keeps the numbers small: how many copies a table can bear depends
#: on how wide its rows are, so a door multiplies what this module answers by the width of the columns.
MAX_COLUMN_COPIES: Final = 1_024
#: The most bytes of predicates written as quoted text in one request.
_MAX_PREDICATE_BYTES: Final = 65_536
#: The longest type name or JSON path, which Lance parses by recursion.
_MAX_PARSED_TEXT: Final = 512
#: The most brackets a quoted text may nest: Lance parses some texts as JSON, a type or a geometry, by recursion.
_MAX_TEXT_NESTING: Final = 256

#: What a comparison or a sum answers, and what a number written in the expression takes.
_NUMBER_BYTES: Final = 8
#: What every call, cast and `||` answers beside its arguments: a hash, a version, a number or a date written as text.
_ANSWER_BYTES: Final = 128
#: The widest item a list of numbers can be turned into, a Decimal256.
_WIDEST_ITEM: Final = 32
#: What a text or binary item of a list takes beside its characters: a view of 16 bytes, and one more so that a half
#: float written as text (19 characters from 2 bytes) is covered.
_TEXT_ITEM: Final = 17


class Built(BaseModel):
    """The most one expression builds for a row: bytes of its own, and copies of the row's own columns."""

    model_config = ConfigDict(frozen=True)

    own_bytes: int
    #: How many copies of a column's value, by the column's dotted path. Every column the expression names is a key.
    #: The column is taken for a list of one-byte items, a boolean among them, which covers a column of any type.
    copies: dict[str, int]
    #: The same for a column that is a text or binary value, which costs its bytes alone.
    text_copies: dict[str, int]


def refuse_unbounded_expressions(expressions: Sequence[tuple[str, str | None]]) -> list[Built]:
    """Refuse a request's expressions when planning or evaluating them could exhaust the process.

    Pass every expression of the request in one call, because some limits hold over all of them. It reads megabytes of
    text, so call it off the event loop. An accepted expression may still build more than the process holds on a table
    with wide rows: multiply the copies by the width of the columns.

    Args:
        expressions: Each expression with the name of its field, which a refusal quotes.

    Returns:
        What each expression builds, in the order given; an absent expression builds nothing.

    Raises:
        InvalidInputError: An expression, or the request's expressions together, pass a limit.
        TypeError: An expression is not a string.
    """
    if len(expressions) > _MAX_EXPRESSIONS:
        raise InvalidInputError(
            f"the request holds {len(expressions)} expressions; at most {_MAX_EXPRESSIONS} are accepted: send them in more than one request"
        )
    request = _Request()
    built = [_read_field(field, sql, request) for field, sql in expressions]
    own_bytes = 0
    copies: Counter[str] = Counter()
    for (field, _), one in zip(expressions, built, strict=True):
        own_bytes += one.own_bytes
        copies.update(one.text_copies)
        if own_bytes > MAX_OWN_BYTES:
            raise InvalidInputError(
                f"{field} brings what the request builds for each row to {own_bytes} bytes; at most {MAX_OWN_BYTES} are accepted: {_BUILD_ELSEWHERE}"
            )
        for column, count in one.text_copies.items():
            if count > MAX_COLUMN_COPIES:
                raise InvalidInputError(
                    f"{field} copies {_shown(column)} {count} times into one value; at most {MAX_COLUMN_COPIES} are accepted: {_BUILD_ELSEWHERE}"
                )
            if copies[column] > MAX_COLUMN_COPIES:
                raise InvalidInputError(
                    f"{field} brings the copies of {_shown(column)} in the request to {copies[column]}; at most {MAX_COLUMN_COPIES} are accepted: "
                    "send the expressions in more than one request"
                )
    return built


def _shown(name: str) -> str:
    """A caller's name for a refusal, cut short since the caller chooses its length."""
    return repr(name if len(name) <= 200 else f"{name[:200]}...")


_BUILD_ELSEWHERE: Final = "build large values on your own compute and write them with merge_insert"


class _Size(Counter[str]):
    """Bytes and copies by column; the bytes an expression adds itself are under a name no column has."""

    #: How many bytes each item is already counted as, if the value is a list. None for a text and for a list of texts,
    #: which cost their characters and never grow by being written as text.
    item_bytes: int | None = 1


_OWN: Final = ""
#: What an operand is: a literal as it is written, or the size of what is built.
type _Value = str | _Size
type _Rule = Callable[[str, list[_Value]], _Size]


class _UnboundedError(ValueError):
    """What is wrong with an expression, as the words that follow its field's name."""


class _Request:
    """What the expressions of one request have held so far."""

    def __init__(self) -> None:
        self._literals = 0
        self._words = 0
        self._predicate_bytes = 0

    def take(self, sql: str) -> str:
        """Count an expression's literals and words, and answer its text with a space for each quoted part."""
        unquoted, quoted = _QUOTED_SQL.subn(" ", sql, count=_MAX_LITERALS + 1)
        if quoted <= _MAX_LITERALS and len(unquoted) > _MAX_UNQUOTED:
            raise _UnboundedError(f"holds {len(unquoted)} characters outside quotes; at most {_MAX_UNQUOTED} are accepted")
        self._literals += quoted
        if self._literals <= _MAX_LITERALS:
            self._literals += sum(1 for _ in _BARE_LITERAL.finditer(unquoted))
        if self._literals > _MAX_LITERALS:
            raise _UnboundedError(f"brings the literals of the request over {_MAX_LITERALS}, which is the most accepted: send them in more than one request")
        self._words += len(_WORD.sub("w", unquoted))
        if self._words > _MAX_WORDS:
            raise _UnboundedError(
                f"brings the words, spaces and signs outside quotes over {_MAX_WORDS} in the request, which is the most accepted: "
                "send the expressions in more than one request"
            )
        return unquoted

    def take_a_predicate(self, text: str) -> None:
        self._predicate_bytes += len(text)
        if self._predicate_bytes > _MAX_PREDICATE_BYTES:
            raise _UnboundedError(f"brings the request's quoted predicates over {_MAX_PREDICATE_BYTES} bytes together, which is the most accepted")


def _read_field(field: str, sql: str | None, request: _Request) -> Built:
    if sql is None:
        return Built(own_bytes=0, copies={}, text_copies={})
    if not isinstance(sql, str):
        raise TypeError(f"{field} must be a SQL string, got {type(sql).__name__}")
    try:
        tokens = _judged_tokens(sql, request)
        copies = _Reader(tokens, request, column_item_bytes=1).whole()
        # the first reading has counted what the expression holds towards the request's limits
        text_copies = _Reader(tokens, _Request(), column_item_bytes=None).whole()
    except _UnboundedError as error:
        raise InvalidInputError(f"{field} {error}") from None
    own_bytes = max(copies.pop(_OWN, 0), text_copies.pop(_OWN, 0))
    return Built(own_bytes=own_bytes, copies=copies, text_copies=text_copies)


def _judged_tokens(sql: str, request: _Request) -> list[_Token]:
    """The words of an expression whose shape is within the limits, so that reading them is cheap."""
    structure = _SIGNED_ITEM.sub(" ", request.take(sql))
    if _UNCOUNTABLE_SQL.search(structure):
        raise _UnboundedError("holds a comment or a $ outside quotes, which is not accepted in an expression")
    tokens = _tokens(sql)
    operators = sum(1 for _ in _OPERATOR.finditer(structure))
    if operators > MAX_CALLER_SQL_OPERATORS:
        raise _UnboundedError(
            f"holds {operators} operators and casts; at most {MAX_CALLER_SQL_OPERATORS} are accepted: pass a large set of values as one IN (...) list"
        )
    if _nests_deeper(structure, _MAX_BRACKETS):
        raise _UnboundedError(f"nests brackets over {_MAX_BRACKETS} deep, which is the most accepted")
    nesting = _nesting(structure)
    if nesting > MAX_CALLER_SQL_NESTING:
        raise _UnboundedError(f"nests calls {nesting} deep; at most {MAX_CALLER_SQL_NESTING} levels are accepted")
    return tokens


_TEXT = r"'[^']*+(?:''[^']*+)*+'|\"[^\"]*+(?:\"\"[^\"]*+)*+\""
_QUOTED_SQL = re.compile(rf"{_TEXT}|`[^`]*+`")
_BARE_LITERAL = re.compile(r"(?<![\w.@#])(?:\.?\d|(?:null|true|false)\b)", re.IGNORECASE)
_WORD = re.compile(r"\w+")
#: The start of a comment or a dollar-quoted string: a quote inside one would hide the operators after it.
_UNCOUNTABLE_SQL = re.compile(r"--|/\*|\$")
#: The sign of a number in a list, which is no operator.
_SIGNED_ITEM = re.compile(r"(?<=[(,])\s*[-+](?=[\d.])")
_OPERATOR = re.compile(
    r"[^\w\s(),.;\]]+"
    r"|\b(?:is(?:\s+not)?|(?:not\s+)?(?:in|between|like|ilike|rlike|regexp|similar|match)|not|and|or|xor|isnull|notnull|member|overlaps|operator|div|at|collate"
    r"|cast|try_cast|safe_cast)\b",
    re.IGNORECASE,
)
_LEVEL = re.compile(r"[()\[\]]|\b(?:case|interval|lambda)\b|[^\w\s(),\]] ?not\b", re.IGNORECASE)
#: The text before a bracket that only groups.
_GROUPS = re.compile(r"(?:^|[^\w ]|\b(?:and|or|in)) ?$", re.IGNORECASE)
_NEGATES = re.compile(r" ?not\b", re.IGNORECASE)


def _nesting(structure: str) -> int:
    """How deep the calls, casts and negated groups of an expression nest, its literals already taken out."""
    text = re.sub(r"\s+", " ", structure)
    levels: list[int] = []
    depth = deepest = 0
    for level in _LEVEL.finditer(text):
        match level[0]:
            case "(" | "[":
                start = level.start()
                groups = _GROUPS.search(text[max(0, start - 5) : start]) and not _NEGATES.match(text, level.end())
                levels.append(0 if groups else 1)
                depth += levels[-1]
            case ")" | "]":
                depth -= levels.pop() if levels else 0
            case _:
                depth += 1
        deepest = max(deepest, depth)
    return deepest


#: What each byte of a text adds to the depth of its brackets.
_BRACKET_STEPS: Final = np.zeros(256, dtype=np.int8)
_BRACKET_STEPS[list(b"([{")] = 1
_BRACKET_STEPS[list(b")]}")] = -1
_DEPTH_CHUNK: Final = 1 << 20


def _nests_deeper(text: str, limit: int) -> bool:
    """Whether the brackets of a text nest deeper than ``limit``. A text of 8 MiB may hold nothing else, hence numpy."""
    if sum(map(text.count, "([{")) <= limit:
        return False
    data = np.frombuffer(text.encode("utf-8", "surrogatepass"), dtype=np.uint8)
    depth = 0
    for start in range(0, len(data), _DEPTH_CHUNK):
        depths = depth + np.cumsum(_BRACKET_STEPS[data[start : start + _DEPTH_CHUNK]], dtype=np.int32)
        # a closing bracket that closes none counts for nothing
        depths -= np.minimum(np.minimum.accumulate(depths), 0)
        if depths.max() > limit:
            return True
        depth = int(depths[-1])
    return False


_NUMBER = r"\d[\w.]*+(?:(?<=[eE])[-+]\d++)?"
_LITERAL = rf"(?:(?:[^\W\d]\w*+\s*+)?(?:{_TEXT})|[-+]?\s*+\.?{_NUMBER}|(?:null|true|false)\b)"
_LITERALS = rf"\s*+(?:{_LITERAL}\s*+(?:,\s*+{_LITERAL}\s*+)*+)?"
#: Lance reads @ and # as letters of a name (pylance 15.0.0).
_PART = r"(?:(?:[^\W\d]|[@#])[\w@#]*+|`[^`]*+`)"
_TOKEN = re.compile(
    rf"(?P<among>\bin\s*+\({_LITERALS}\))"
    rf"|(?P<listed>\[{_LITERALS}\])"
    rf"|(?P<text>{_TEXT})"
    rf"|(?P<number>{_NUMBER})"
    r"|(?P<cast>::\s*+[^\W\d]\w*+(?:\s*+\([\d\s,]*+\))?(?:\s*+\[\d*+\])?)"
    rf"|(?P<name>{_PART}(?:\s*+\.\s*+{_PART})*+)"
    r"|(?P<join>\|\|)"
    r"|(?P<open>[(\[])|(?P<close>[)\]])|(?P<comma>,)"
    r"|(?P<symbol>[|:.;'\"`]|[^\w\s()\[\],|:.;'\"`@#]++)",
    re.IGNORECASE,
)
_NAME_PART = re.compile(_PART)


class _Token(BaseModel):
    model_config = ConfigDict(frozen=True)

    kind: str
    text: str


def _tokens(sql: str) -> list[_Token]:
    found: list[_Token] = []
    for match in _TOKEN.finditer(sql):
        if len(found) == _MAX_TOKENS:
            raise _UnboundedError(f"is too long: at most {_MAX_TOKENS} words, numbers and signs are accepted, and a list of literals counts as one")
        token = _Token(kind=match.lastgroup or "symbol", text=match[0])
        if token.kind in {"text", "listed"} and _nests_deeper(token.text, _MAX_TEXT_NESTING):
            raise _UnboundedError(f"holds a text that nests brackets over {_MAX_TEXT_NESTING} deep, which is the most accepted")
        found.append(token)
    return found


#: Words that are never a column unless they stand in backticks.
_RESERVED: Final = frozenset({"and", "or", "not", "is", "in", "between", "like", "ilike", "distinct", "from", "for"})
#: Words that are an operator after a value and may name a column elsewhere.
_INFIX: Final = frozenset(
    {"at", "collate", "div", "escape", "isnull", "match", "member", "notnull", "operator", "overlaps", "regexp", "rlike", "similar", "xor"}
)
_CONSTANTS: Final = frozenset({"null", "true", "false"})
_LAMBDA_CALLS: Final = frozenset({"array_any_match", "any_match", "list_any_match", "array_filter", "list_filter"})
_QUOTED_PREDICATE_CALLS: Final = frozenset({"any_element", "filter_elements", "transform_elements"})


class LoneOperand(BaseModel):
    """An expression that is one quoted text or one column: the one of the two it is, without its quotes."""

    model_config = ConfigDict(frozen=True)

    text: str | None = None
    column: str | None = None


def lone_literal_or_column(sql: str) -> LoneOperand | None:
    """Read an expression that is only a quoted text or a name, `null` among the names; None for any other."""
    match = _TOKEN.fullmatch(sql.strip())
    if match is None:
        return None
    if match.lastgroup == "text":
        return LoneOperand(text=_text(match[0]))
    return LoneOperand(column=_path(match[0])) if match.lastgroup == "name" else None


def _path(name: str) -> str:
    return ".".join(part[0].strip("`") for part in _NAME_PART.finditer(name))


class _Reader:
    """Reads an expression once, from left to right, and keeps the largest value built anywhere in it."""

    def __init__(self, tokens: Sequence[_Token], request: _Request, *, column_item_bytes: int | None) -> None:
        self._tokens = tokens
        self._request = request
        #: What every column is taken for, as in ``_Size.item_bytes``.
        self._column_item_bytes = column_item_bytes
        self._at = 0
        self._largest = _Size()
        self._parameter: str | None = None

    def whole(self) -> _Size:
        while self._at < len(self._tokens):
            self._keep(_size(self._segment()))
            self._at += 1
        return self._largest

    def _keep(self, size: _Size) -> None:
        _widen(self._largest, size)

    def _kind(self, ahead: int = 0) -> str | None:
        at = self._at + ahead
        return self._tokens[at].kind if at < len(self._tokens) else None

    def _is(self, text: str, ahead: int = 0) -> bool:
        at = self._at + ahead
        return at < len(self._tokens) and self._tokens[at].text == text

    def _segment(self) -> _Value:
        """Read up to the next comma or closing bracket: the values joined by ``||`` between two operators add up."""
        runs: list[list[_Value]] = [[]]
        while self._at < len(self._tokens):
            token = self._tokens[self._at]
            word = token.text.lower()
            if token.kind in {"comma", "close"}:
                break
            if token.kind == "name" and word == "as":
                runs = [[_cast(self._largest_run(runs), self._type_name())]]
            elif token.kind in {"join", "cast"}:
                self._at += 1
            elif token.kind == "symbol":
                _refuse_a_symbol(token.text)
                self._at += 1
                runs.append([])
            elif token.kind == "among" or (token.kind == "name" and (word in _RESERVED or (word in _INFIX and runs[-1]))):
                self._at += 1
                runs.append([])
            else:
                runs[-1].append(self._operand())
        return self._largest_run(runs)

    def _largest_run(self, runs: list[list[_Value]]) -> _Value:
        if len(runs) == 1 and len(runs[0]) == 1:
            return runs[0][0]
        if len(runs) == 1:
            built = _joined(runs[0])
        else:
            # a lone literal beside an operator is copied into no row
            sizes = [_joined(run) for run in runs if run and not (len(run) == 1 and isinstance(run[0], str))]
            widest = max((size.item_bytes or 1 for size in sizes), default=1)
            built = _Size({_OWN: _NUMBER_BYTES})
            for size in sizes:
                self._keep(_with_items_of(size, widest))
                _widen(built, size)
        self._keep(built)
        return built

    def _type_name(self) -> str:
        """Read the type of a ``CAST(x AS type)``, up to the comma or bracket that ends the argument."""
        words: list[str] = []
        depth = 0
        while self._at < len(self._tokens) and not (depth == 0 and self._kind() in {"close", "comma"}):
            depth += {"open": 1, "close": -1}.get(self._tokens[self._at].kind, 0)
            words.append(self._tokens[self._at].text)
            self._at += 1
        return " ".join(words[1:])

    def _operand(self) -> _Value:
        token = self._tokens[self._at]
        self._at += 1
        value: _Value
        match token.kind:
            case "text" | "number" | "listed":
                value = token.text
            case "open" if token.text == "[":
                value = _put_together("[", self._bracket())
            case "open":
                values = self._bracket()
                value = values[0] if len(values) == 1 else _largest(values)
            case _:
                value = self._named(token.text)
        return self._accessed(value)

    def _bracket(self) -> list[_Value]:
        """Read the segments of a bracket already opened, and pass the one that closes it."""
        values: list[_Value] = []
        while self._at < len(self._tokens) and self._kind() != "close":
            if self._kind() == "comma":
                self._at += 1
                continue
            values.append(self._segment())
        self._at += 1
        return values

    def _accessed(self, value: _Value) -> _Value:
        """Read the casts, indexes and fields after a value; an index or a field answers a part of it."""
        while self._at < len(self._tokens):
            if self._kind() == "cast":
                value = _cast(value, self._tokens[self._at].text.lstrip(": "))
                self._at += 1
            elif self._kind() == "listed":
                self._at += 1
            elif self._is("["):
                self._at += 1
                for index in self._bracket():
                    self._keep(_size(index))
            elif self._is(".") and self._kind(1) == "name":
                self._at += 2
            else:
                break
        return value

    def _named(self, text: str) -> _Value:
        path = _path(text)
        if self._is("("):
            self._at += 1
            return self._call(path.rpartition(".")[2].lower())
        if text.lower() in _CONSTANTS:
            return text
        if self._kind() == "text":  # a literal with its type before it, as in date '2020-01-01'
            self._at += 1
            return self._tokens[self._at - 1].text
        if self._parameter is not None and path.partition(".")[0] != self._parameter:
            raise _UnboundedError(f"names {_shown(path)} in a lambda; its body may name only its own parameter, {_shown(self._parameter)}")
        column = _Size({path: 1})
        if self._parameter is None:  # a lambda's parameter is an item of a list, whatever the column holds
            column.item_bytes = self._column_item_bytes
        self._keep(column)
        return column

    def _call(self, name: str) -> _Size:
        if name in _LAMBDA_CALLS:
            built = self._call_with_a_lambda(name)
        else:
            arguments = self._bracket()
            if not arguments:
                built = _Size()
            elif name in _QUOTED_PREDICATE_CALLS:
                built = self._call_with_a_quoted_predicate(name, arguments)
            elif name in _SEARCHES:
                self._keep(_searched(arguments))
                built = _Size()
            else:
                built = _RULES.get(name, _add)(name, arguments)
        built = _answered(built)
        self._keep(built)
        return built

    def _call_with_a_quoted_predicate(self, name: str, arguments: list[_Value]) -> _Size:
        predicate = _text(arguments[1]) if len(arguments) == 2 else None
        if predicate is None:
            raise _UnboundedError(f"calls {name}() with something else than a list and one quoted text, which is the only form accepted")
        self._request.take_a_predicate(predicate)
        items = _size(arguments[0])
        element = _Reader(_judged_tokens(predicate, self._request), self._request, column_item_bytes=1).whole()
        grown = _times(items, _element_growth(name, element))
        self._keep(grown)
        return grown if name == "transform_elements" else items

    def _call_with_a_lambda(self, name: str) -> _Size:
        items = _size(self._segment())
        parameter = self._tokens[self._at + 1].text if self._kind() == "comma" and self._kind(1) == "name" else ""
        if self._parameter is not None or not parameter.isidentifier() or not self._is("->", 2):
            raise _UnboundedError(f"calls {name}() with something else than a list and one x -> condition, which is the only form accepted")
        self._at += 3
        outside, self._largest, self._parameter = self._largest, _Size(), parameter
        for value in self._bracket():
            self._keep(_size(value))
        body, self._largest, self._parameter = self._largest, outside, None
        self._keep(_times(items, _element_growth(name, body)))
        return items if name.endswith("filter") else _Size()


def _refuse_a_symbol(symbol: str) -> None:
    if symbol == ":":
        raise _UnboundedError("holds a single ':', which is not accepted: read a JSON field with json_get, a part of a list with array_slice")
    if "=>" in symbol.replace("<=>", ""):
        raise _UnboundedError("names a function's argument with =>, which is not accepted: pass the arguments in their order")
    if "->" in symbol:
        raise _UnboundedError("holds a ->, which is accepted only in array_any_match() and array_filter()")


def _widen(into: _Size, size: _Size) -> None:
    """Raise each count of ``into`` to the one in ``size``; Counter's own ``|=`` walks the whole of ``into`` every time."""
    for key, count in size.items():
        if count > into[key]:
            into[key] = count


def _size(value: _Value) -> _Size:
    if not isinstance(value, str):
        return value
    text = _text(value)
    if text is not None:
        return _texts(_Size({_OWN: _byte_length(text)}))
    size = _Size({_OWN: _byte_length(value) + _NUMBER_BYTES * (value.count(",") + 1)})
    size.item_bytes = None if "'" in value or '"' in value else _NUMBER_BYTES
    return size


def _byte_length(text: str) -> int:
    return len(text) if text.isascii() else len(text.encode("utf-8", "surrogatepass"))


def _total(values: Iterable[_Value]) -> _Size:
    total = _Size()
    for value in values:
        total.update(_size(value))
    return total


def _largest(values: Iterable[_Value]) -> _Size:
    largest = _Size()
    for value in values:
        _widen(largest, _size(value))
    return largest


def _times(size: _Size, times: int) -> _Size:
    """So many copies of a value, one that holds nothing counted as a byte."""
    built = _Size({key: max(1, count) * times for key, count in size.items()})
    built.item_bytes = size.item_bytes
    return built


def _answered(size: _Size) -> _Size:
    built = _times(size, 1)
    built[_OWN] += _ANSWER_BYTES
    return built


def _texts(size: _Size) -> _Size:
    """The same size, known to be a text or a list of texts."""
    size.item_bytes = None
    return size


def _joined(run: list[_Value]) -> _Size:
    """The values between two operators; more than one are joined by ``||``, which refuses lists (pylance 15.0.0)."""
    if len(run) == 1:
        return _size(run[0])
    return _texts(_total([*run, _Size({_OWN: _ANSWER_BYTES * len(run)})]))


def _as_text(value: _Value) -> _Size:
    """A value written as text, which many functions do to a list too.

    Measured on pylance 15.0.0: the most is 9.5 characters for each byte of a half float, and 77 for a Decimal256.
    """
    size = _size(value)
    if size.item_bytes is None:
        return size
    return _texts(_times(size, min(10, -(-80 // size.item_bytes))))


def _with_items_of(size: _Size, width: int) -> _Size:
    """A list whose items are made at least so many bytes wide."""
    if size.item_bytes is None or size.item_bytes >= width:
        return size
    built = _times(size, -(-width // size.item_bytes))
    built.item_bytes = width
    return built


_NULL = re.compile(r"\bnull\b", re.IGNORECASE)


def _put_together(_name: str, arguments: list[_Value]) -> _Size:
    """One list made of all the arguments, each widened to the type that holds them all, which may be a text."""
    sizes = [_size(argument) for argument in arguments]
    with_a_text = any(size.item_bytes is None for size in sizes)
    widened = [_with_items_of(size, _TEXT_ITEM if with_a_text else _WIDEST_ITEM) for size in sizes]
    built = _total([*widened, _Size({_OWN: _WIDEST_ITEM * len(sizes)})])
    nulls = sum(len(_NULL.findall(argument)) for argument in arguments if isinstance(argument, str) and _text(argument) is None)
    if nulls:  # a null takes the whole width of a fixed-size type beside it
        built.update(_times(_largest(argument for argument in arguments if not isinstance(argument, str)), nulls))
    built.item_bytes = None if with_a_text else _WIDEST_ITEM
    return built


def _pick(name: str, arguments: list[_Value]) -> _Size:
    """One of the arguments. Beside a quoted text none of them is a list, which pylance 15.0.0 refuses."""
    if any(_text(argument) is not None for argument in arguments):
        return _texts(_total(arguments))
    return _put_together(name, arguments)


def _searched(arguments: list[_Value]) -> _Size:
    """What a search in a list holds meanwhile: the list and what is looked for, cast to the type that holds both.

    Beside quoted texts the list keeps its type. A literal is held once, not for each row.
    """
    built = [argument for argument in arguments if not isinstance(argument, str)]
    if all(isinstance(argument, str) and _size(argument).item_bytes is None for argument in arguments[1:]):
        return _total(built)
    return _total(_with_items_of(size, _WIDEST_ITEM) for size in built)


_TEXT_TYPE = re.compile(r"(?:n?var)?char(?:acter)?\b|text\b|string\b", re.IGNORECASE)


def _cast(value: _Value, type_name: str) -> _Value:
    """A SQL cast. A literal stays the literal it is; a list is accepted by no SQL cast of pylance 15.0.0."""
    if "[" in type_name or "<" in type_name:
        return _answered(_with_items_of(_size(value), _WIDEST_ITEM))
    if isinstance(value, str):
        return value
    built = _answered(value)
    built.item_bytes = None if _TEXT_TYPE.match(type_name) else 1
    return built


def _text(value: _Value) -> str | None:
    """The characters of a quoted literal, None for anything else."""
    if not isinstance(value, str) or value[:1] not in {"'", '"'}:
        return None
    return value[1:-1].replace(value[0] * 2, value[0])


def _element_growth(name: str, built: _Size) -> int:
    """How many times its list a function over elements builds, an element taken to be one byte wide."""
    fields: Counter[str] = Counter()
    for path, count in built.items():
        if path != _OWN:
            fields[path.partition(".")[0]] += count
    growth = max(fields.values(), default=0) + built[_OWN]
    if growth > MAX_COLUMN_COPIES:
        raise _UnboundedError(f"builds {growth} times each element of {name}(); at most {MAX_COLUMN_COPIES} are accepted: {_BUILD_ELSEWHERE}")
    return max(1, growth)


def _add(_name: str, arguments: list[_Value]) -> _Size:
    return _total(arguments)


def _refuse(name: str, _arguments: list[_Value]) -> _Size:
    raise _UnboundedError(f"calls {name}(), which builds a value of any size and is not accepted: {_BUILD_ELSEWHERE}")


def _answer_alone(_name: str, _arguments: list[_Value]) -> _Size:
    """A number, a character or a hash, which holds nothing of the arguments."""
    return _texts(_Size())


def _keep_the_first(_name: str, arguments: list[_Value]) -> _Size:
    return _size(arguments[0])


def _name_the_fields(_name: str, arguments: list[_Value]) -> _Size:
    return _total(arguments[1::2])


def _whole_number(name: str, arguments: list[_Value]) -> int:
    value = arguments[1] if len(arguments) > 1 else None
    if not isinstance(value, str) or not re.fullmatch(r"[0-9]{1,18}", value):
        raise _UnboundedError(f"calls {name}() with something else than a plain whole number as its second argument, which is the only form accepted")
    return int(value)


def _constant(name: str, arguments: list[_Value], at: int) -> str:
    """The quoted text a call takes at a position, refused when it is anything else; empty where the call ends before."""
    if len(arguments) <= at:
        return ""
    text = _text(arguments[at])
    if text is None:
        raise _UnboundedError(f"calls {name}() with something else than one quoted text as argument {at + 1}, which is the only form accepted")
    return text


def _repeat(name: str, arguments: list[_Value]) -> _Size:
    return _texts(_times(_size(arguments[0]), _whole_number(name, arguments)))


def _pad(name: str, arguments: list[_Value]) -> _Size:
    return _texts(_total([arguments[0], _Size({_OWN: 4 * _whole_number(name, arguments)})]))


def _replace(name: str, arguments: list[_Value]) -> _Size:
    replaced = len((_text(arguments[1]) if len(arguments) > 1 else None) or "")
    put = _byte_length(_constant(name, arguments, 2))
    if not replaced:  # an empty text is found between every two characters
        return _texts(_total([_times(_size(arguments[0]), 1 + put), _Size({_OWN: put})]))
    return _texts(_times(_size(arguments[0]), max(1, -(-put // replaced))))


def _regexp_replace(name: str, arguments: list[_Value]) -> _Size:
    text = _as_text(arguments[0])
    put = _constant(name, arguments, 2)
    everywhere = len(arguments) > 3 and "g" in (_text(arguments[3]) or "g")
    copies = 1 + _byte_length(put) if everywhere else 1 + put.count("$") + put.count("\\")
    return _texts(_total([_times(text, copies), _Size({_OWN: _byte_length(put)})]))


def _regexp_match(name: str, arguments: list[_Value]) -> _Size:
    groups = 1 + _constant(name, arguments, 1).count("(")
    return _texts(_total([_times(_as_text(arguments[0]), groups), _Size({_OWN: _TEXT_ITEM * groups})]))


def _join_the_items(name: str, arguments: list[_Value]) -> _Size:
    """The items as text with a separator between them.

    A number is written with all its digits, up to 315 for a double (pylance 15.0.0), so 40 characters for each byte.
    """
    items = _size(arguments[0])
    between = _byte_length(_constant(name, arguments, 1)) + _byte_length(_constant(name, arguments, 2))
    if items.item_bytes is None:
        return _texts(_times(items, 1 + between))
    return _texts(_times(items, min(40, -(-320 // items.item_bytes)) + -(-between // items.item_bytes)))


def _write_as_text(_name: str, arguments: list[_Value]) -> _Size:
    return _texts(_total(map(_as_text, arguments)))


def _keep_the_characters(_name: str, arguments: list[_Value]) -> _Size:
    return _texts(_total(arguments))


def _join_with_a_separator(_name: str, arguments: list[_Value]) -> _Size:
    return _texts(_total([*map(_as_text, arguments[1:]), _times(_as_text(arguments[0]), len(arguments) - 1)]))


def _format(_name: str, arguments: list[_Value]) -> _Size:
    return _texts(_times(_total(arguments[1:]), 18))


def _replace_items(name: str, arguments: list[_Value]) -> _Size:
    put = arguments[2] if len(arguments) > 2 else ""
    if not isinstance(put, str):
        raise _UnboundedError(f"calls {name}() with something else than one literal as argument 3, which is the only form accepted")
    if _size(put).item_bytes is None:
        return _texts(_times(_size(arguments[0]), _TEXT_ITEM + _byte_length(put)))
    return _with_items_of(_size(arguments[0]), _WIDEST_ITEM)


def _translate(_name: str, arguments: list[_Value]) -> _Size:
    put = _text(arguments[2]) if len(arguments) > 2 else None
    return _times(_as_text(arguments[0]), 1 if put is not None and put.isascii() else 4)


def _convert(_name: str, arguments: list[_Value]) -> _Size:
    """A cast to the type of another value: its width is the other value's, which adds up beside the first."""
    return _total(_with_items_of(_size(argument), _WIDEST_ITEM) for argument in arguments)


def _items_of(width: int) -> _Rule:
    return lambda _name, arguments: _with_items_of(_total(arguments), width)


def _text_times(times: int) -> _Rule:
    """A rule for a function whose text is at most so many times what it is given."""
    return lambda _name, arguments: _texts(_times(_total(arguments), times))


def _times_given(times: int) -> _Rule:
    return lambda _name, arguments: _times(_total(arguments), times)


def _parsed(name: str, arguments: list[_Value]) -> str:
    """The type name or JSON path of a call, which Lance parses by recursion."""
    text = _constant(name, arguments, 1)
    if len(text) > _MAX_PARSED_TEXT:
        raise _UnboundedError(f"calls {name}() with a text of {len(text)} characters as argument 2; at most {_MAX_PARSED_TEXT} are accepted")
    return text


#: Bytes of one value by its Arrow type name; Lance reads these names in this spelling only (pylance 15.0.0).
_WIDTHS: Final = frozendict[str, int](
    {
        **dict.fromkeys(("Null", "Boolean", "Int8", "UInt8"), 1),
        **dict.fromkeys(("Int16", "UInt16", "Float16"), 2),
        **dict.fromkeys(("Int32", "UInt32", "Float32", "Date32", "Time32", "Decimal32"), 4),
        **dict.fromkeys(("Int64", "UInt64", "Float64", "Date64", "Time64", "Timestamp", "Duration", "Decimal64"), 8),
        **dict.fromkeys(("Interval", "Decimal128"), 16),
        "Decimal256": 32,
        **dict.fromkeys(("Utf8", "LargeUtf8", "Utf8View", "Binary", "LargeBinary", "BinaryView"), _TEXT_ITEM),
    }
)
_CHARACTERS: Final = frozenset({"Utf8", "LargeUtf8", "Utf8View", "Binary", "LargeBinary", "BinaryView"})
_LISTS: Final = frozenset({"List", "LargeList", "ListView", "LargeListView", "Map"})
_HOLDERS: Final = frozenset({"Struct", "Dictionary", "RunEndEncoded"})
#: A field's name stands in quotes and may hold any sign, so it is passed as a whole.
_TYPE_WORD = re.compile(r'"(?:[^"\\]|\\.)*+"|non-null|\w+|[()]')
_PASSED_WORDS: Final = frozenset({"non-null", "x", "sorted", "unsorted"})


class _ArrowType(BaseModel):
    """What a cast to an Arrow type builds."""

    model_config = ConfigDict(frozen=True)

    #: Bytes of one value beside what its texts and lists hold.
    width: int
    #: How many times what is cast the texts and lists of one value take, an item taken to be one byte wide.
    copies: int = 0
    #: What each item is counted as, as in ``_Size``.
    item_bytes: int | None = 1


def _arrow_type(words: list[str]) -> _ArrowType:
    """Read one type from the front of ``words``, which come last first."""
    name = words.pop() if words else ""
    held: list[_ArrowType] = []
    length: int | None = None
    if name in _LISTS or name in _HOLDERS or name.startswith("FixedSize"):
        while words and (word := words.pop()) != ")":
            if word.isdecimal():
                length = int(word)
            elif word != "(" and word not in _PASSED_WORDS and not word.startswith('"'):
                words.append(word)
                held.append(_arrow_type(words))
    elif words and words[-1] == "(":
        depth = 0
        while words:
            depth += {"(": 1, ")": -1}.get(words.pop(), 0)
            if depth == 0:
                break
    width, copies = sum(one.width for one in held), sum(one.copies for one in held)
    if name in _WIDTHS:
        texts = name in _CHARACTERS
        return _ArrowType(width=_WIDTHS[name], copies=10 if texts else 0, item_bytes=None if texts else 1)
    if name in _LISTS and held:
        return _ArrowType(width=width + _NUMBER_BYTES, copies=max(width, copies), item_bytes=None if held[0].item_bytes is None else width)
    if name in _HOLDERS and held:
        return _ArrowType(width=width, copies=copies)
    if name == "FixedSizeList" and held and length is not None:
        return _ArrowType(width=length * width, copies=max(copies, _TEXT_ITEM) if copies else 0)
    if name == "FixedSizeBinary" and length is not None:
        return _ArrowType(width=length)
    raise _UnboundedError(f"casts to a type whose width is not known, {_shown(name)}: name an Arrow type such as Utf8, Float32 or List(Int64)")


def _cast_to_an_arrow_type(name: str, arguments: list[_Value]) -> _Size:
    if len(arguments) < 2:
        return _total(arguments)
    words = _TYPE_WORD.findall(_parsed(name, arguments))
    if words and words[0] in _CHARACTERS:
        return _texts(_total([_as_text(arguments[0]), _Size({_OWN: _TEXT_ITEM})]))
    target = _arrow_type(words[::-1])
    built = _total([_Size({_OWN: target.width}), *([_times(_size(arguments[0]), target.copies)] if target.copies else [])])
    built.item_bytes = target.item_bytes
    return built


def _follow_a_json_path(name: str, arguments: list[_Value]) -> _Size:
    if "**" in _parsed(name, arguments):
        raise _UnboundedError(f"calls {name}() with a path that holds **, which is not accepted: name each step of the path")
    return _size(arguments[0])


def _get_a_field(name: str, arguments: list[_Value]) -> _Size:
    if len(arguments) < 2:  # Lance panics on it (pylance 15.0.0)
        raise _UnboundedError(f"calls {name}() without the name of a field")
    return _size(arguments[0])


def _of_lists(*names: str) -> tuple[str, ...]:
    return tuple(prefix + name for prefix in ("array_", "list_") for name in names)


#: Functions that look for a value in a list and answer a number or a boolean.
_SEARCHES: Final = frozenset(_of_lists("has", "has_any", "has_all", "contains", "position", "indexof"))

#: What a function builds from its arguments, to which each call adds ``_ANSWER_BYTES``; one not named here answers at most
#: its arguments together and those bytes. A test builds each function pylance 15.0.0 knows and holds it to its rule.
_RULES: Final = frozendict[str, _Rule](
    {
        **dict.fromkeys(("range", "generate_series", *_of_lists("repeat", "resize")), _refuse),
        # these write a type or its metadata out, or fill the shorter list with nulls of any width
        **dict.fromkeys(("arrow_typeof", "arrow_field", "arrow_metadata", "arrays_zip", "list_zip"), _refuse),
        **dict.fromkeys(_of_lists("replace", "replace_n", "replace_all"), _replace_items),
        **dict.fromkeys(_of_lists("to_string", "join"), _join_the_items),
        **dict.fromkeys(
            (
                *_of_lists("append", "prepend", "push_back", "push_front", "concat", "cat", "union", "intersect", "except"),
                *_of_lists("remove", "remove_n", "remove_all"),
                *("make_array", "nvl2"),
            ),
            _put_together,
        ),
        **dict.fromkeys(("coalesce", "nullif", "least", "greatest"), _pick),
        **dict.fromkeys(
            (
                *("md5", "sha224", "sha256", "sha384", "sha512", "digest", "to_hex", "chr", "ascii", "strpos", "levenshtein"),
                *("length", "char_length", "character_length", "octet_length", "bit_length", "cardinality", *_of_lists("length")),
            ),
            _answer_alone,
        ),
        **dict.fromkeys(_of_lists("add", "scale", "subtract", "normalize"), _items_of(16)),
        **dict.fromkeys(_of_lists("positions"), _items_of(_WIDEST_ITEM)),
        **dict.fromkeys(("cast_to_type", "try_cast_to_type"), _convert),
        **dict.fromkeys(("arrow_cast", "arrow_try_cast"), _cast_to_an_arrow_type),
        **dict.fromkeys(("cast", "try_cast", "safe_cast"), _keep_the_first),
        **dict.fromkeys(("concat", "reverse", "nvl", "ifnull", "substr_index", "overlay"), _write_as_text),
        **dict.fromkeys(("btrim", "trim", "ltrim", "rtrim", "substr", "substring", "left", "right", "split_part"), _keep_the_characters),
        **dict.fromkeys(("upper", "initcap"), _text_times(3)),
        "lower": _text_times(2),
        "encode": _text_times(2),
        **dict.fromkeys(("string_to_array", "string_to_list"), _text_times(_TEXT_ITEM)),
        **dict.fromkeys(("to_char", "date_format"), _format),
        **dict.fromkeys(("json_extract", "json_exists", "json_array_length", "json_array_contains"), _follow_a_json_path),
        **dict.fromkeys(("st_geomfromtext", "st_geometryfromtext", "st_wkttosql"), _times_given(5)),
        "st_dump": _times_given(3),
        "st_astext": _text_times(40),
        "get_field": _get_a_field,
        "named_struct": _name_the_fields,
        "repeat": _repeat,
        "lpad": _pad,
        "rpad": _pad,
        "replace": _replace,
        "regexp_replace": _regexp_replace,
        "regexp_match": _regexp_match,
        "concat_ws": _join_with_a_separator,
        "translate": _translate,
    }
)
