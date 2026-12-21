"""A name is any NFC text of 1 to 255 characters with no `$`, `+`, `/`, control character or edge whitespace, and one
such character anywhere makes it no name (ADR 0173 §4).

The doors' own refusals and their wiring are `tests/integration/test_a_naming_door_refuses_a_segment_that_is_not_a_name.py`.
"""

import unicodedata

import pytest
from hypothesis import given
from hypothesis import strategies as st
from lance_namespace import InvalidInputError

from catalog.core.identifiers import MAX_NAME_LENGTH, require_names


def _is_a_name(text: str) -> bool:
    return (
        0 < len(text) <= MAX_NAME_LENGTH
        and unicodedata.is_normalized("NFC", text)
        and text == text.strip()
        and not any(char in "$+/" or unicodedata.category(char) == "Cc" for char in text)
    )


#: Drawn half from the characters ADR 0173 §4 keeps in a name that a narrower rule would refuse (a space between
#: characters, the IAM wildcards, `%`), so a rule that refused one is found in every run.
name_characters = st.one_of(st.sampled_from(" *?%a"), st.characters(codec="utf-8", exclude_categories=["Cc", "Cs"], exclude_characters="$+/"))
names = st.text(name_characters, min_size=1, max_size=MAX_NAME_LENGTH).map(lambda text: unicodedata.normalize("NFC", text).strip()).filter(_is_a_name)
held = st.sampled_from(["$", "+", "/", "\x00", "\x1f", "\x7f", "\x85"])


@given(st.lists(names, min_size=1, max_size=4))
def test_text_the_rule_admits_is_a_name(segments: list[str]) -> None:
    require_names(segments)


@given(names, held, st.data())
def test_one_held_or_control_character_anywhere_makes_it_no_name(name: str, char: str, data: st.DataObject) -> None:
    at = data.draw(st.integers(min_value=0, max_value=len(name)))
    spelled = name[:at] + char + name[at:]

    with pytest.raises(InvalidInputError, match="is not a name"):
        require_names([spelled])
