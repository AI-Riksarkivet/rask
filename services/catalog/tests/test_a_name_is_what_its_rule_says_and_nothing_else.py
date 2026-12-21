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


#: Drawn half from the characters ADR 0173 §4 keeps in a name that a narrower rule would refuse (a space between
#: characters, the IAM wildcards, `%`), so a rule that refused one is found in every run.
name_characters = st.one_of(st.sampled_from(" *?%a"), st.characters(codec="utf-8", exclude_categories=["Cc", "Cs"], exclude_characters="$+/"))
#: A name by construction, so the rule is not spelled a second time here: NFC makes no held or control character out of
#: another and at most triples a text's length (measured over every code point, Python 3.15).
names = st.text(name_characters, min_size=1, max_size=MAX_NAME_LENGTH // 3).map(lambda text: unicodedata.normalize("NFC", text).strip()).filter(bool)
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
