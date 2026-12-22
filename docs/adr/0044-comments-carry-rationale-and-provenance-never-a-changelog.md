# 0044. Comments carry rationale and provenance, never a changelog of the prose (2026-08-30, owner ruling)

**Status:** accepted.

**Decision.** The default is no comment and a docstring of one line. A sentence of prose in a module stays when a reader
would do something wrong without it.

| Kind | Example | Verdict |
| --- | --- | --- |
| **Contract**: what a caller must know and the signature does not say | *"A refused write leaves the staged manifest; the orphan check removes it."* | stays |
| **Rationale**: a reason the code cannot show: a security rule, a race, an upstream behaviour with its version | *"Sort and cap first, validate second: validating first builds a list of every job in the cluster before the cap applies."* | stays |
| **Measurement** | *"A waiter holds a request thread, and reads would wait behind more than this many."* | stays beside the constant it explains, nowhere else |
| **History**: what the code or its comment used to be | *"This docstring used to say the lookup was cached."* | out |
| **Record keeping**: a ticket id, a date, who decided, a defence of a choice nobody questions, another component's decision | *"Split out of the settings class for LH-113."* | out |

A sentence a change makes false is replaced. It is not annotated: a correction added below leaves two claims standing, and
a reader takes the wrong one. What the past explains belongs in a decision record or the commit message.

**Amended 2026-12-22 (owner).** The first form of this decision (2026-08-30) kept every dated measurement and ruling, and
left the prose already written alone, about 35,000 lines, because a sweep would be too large to review. Four months later
more than a third of the production lines were still prose, and a reader had to dig a function's contract out of its
history. The tree was swept, each file read by someone who judged its sentences one by one, with a check that no code
changed.

**What the gate can and cannot do.** `scripts/comment_history_gate.py` reads added lines only, in the commit hook and in
CI. It fires on prose whose
subject is prose ("used to say", "no longer claims"), which can be deleted without losing anything about the code. It
cannot catch a changelog of past code decisions, since nothing in the wording separates these two:

```python
# Validating every job before the sort built a list of every job before the cap.   # rationale: keep
# Sorting moved above validation on 2026-08-12 when the profile came back.         # history: banned
```

Only a reader can tell them apart, so passing the gate is a floor, not conformance. It also has false positives, at least
one in twenty of what it flags over the whole tree, so its whole-tree count (`--report`) never gates anything.
