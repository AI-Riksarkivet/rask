"""Refuse an added comment whose subject is an earlier comment ("this docstring used to say").

It judges added lines only, and about one match in twenty is wrong, mostly on prose that quotes text a user sees. A
comment that tells the code's history passes, because no pattern tells it from a reason: that is left to review
(`docs/adr/0044-comments-carry-rationale-and-provenance-never-a-changelog.md`).

Usage:
    uv run python scripts/comment_history_gate.py --staged        # pre-commit (prek.toml)
    uv run python scripts/comment_history_gate.py --base origin/main
    uv run python scripts/comment_history_gate.py --diff changes.diff     # a tree with no .git (CI's Dagger lane)
    uv run python scripts/comment_history_gate.py --paths a.py b.ts   # whole files, for a new file
    uv run python scripts/comment_history_gate.py --report            # whole tree, ADVISORY, never gates
"""

import argparse
import io
import re
import shutil
import subprocess
import sys
import token
import tokenize
from pathlib import Path

from pydantic import BaseModel, Field


REPO_ROOT = Path(__file__).resolve().parent.parent

RULE_DOC = "docs/adr/0044-comments-carry-rationale-and-provenance-never-a-changelog.md"

#: The gate and its test hold the banned phrasings.
EXEMPT_PATHS = frozenset(
    {
        "scripts/comment_history_gate.py",
        "tests/unit/test_comment_history_gate.py",
    }
)

#: Python is tokenized; the rest is judged by how a line begins (`_prose_lines_by_prefix`). Markdown is left out: a doc may
#: keep its history.
PYTHON_SUFFIXES = frozenset({".py", ".pyi"})
PREFIX_COMMENT_SUFFIXES = frozenset({".ts", ".tsx", ".js", ".mjs", ".cjs", ".svelte", ".go"})
HASH_COMMENT_SUFFIXES = frozenset({".sh", ".yaml", ".yml", ".toml", ".dockerfile", ".fga"})
HASH_COMMENT_NAMES = frozenset({"Makefile", "Dockerfile", ".importlinter"})

SKIP_DIR_PARTS = frozenset({".venv", "node_modules", "__pycache__", ".svelte-kit", "dist", "build", ".turbo", "third_party", "site"})


class Band(BaseModel):
    """One family of banned phrasings, with the reason a finding prints."""

    name: str
    regex: str
    why: str


# A band matches only where the subject is text: a prose noun stands before the verb, or only text can do what the verb says.
# Code also reads, describes and asserts ("routes.py used to read get_settings()"). A comment that slips through costs less
# than a commit refused over correct prose.

#: `test`, `file`, `module` and `text` also name code, so they are left out.
_PROSE_NOUN = r"(?:docstring|doc-string|comment|line|bullet|sentence|paragraph|wording|phrasing|prose|caption|heading|blurb)s?"

#: Up to two words between the article and the noun: "the reader's docstring", "the `load` docstring".
_NOUN_GAP = r"(?:[\w'`\u2019-]+\s+){0,2}"

#: Verbs only text performs, matched with any subject. A verb code can also perform belongs in the next list.
_TEXT_ONLY = "say|says|said|claim|claims|claimed|imply|implies|implied|advertise|advertises|advertised|cite|cites|cited|mention|mentions|mentioned"

#: Verbs matched only after a prose noun.
_NEEDS_A_PROSE_SUBJECT = "read|reads|state|states|stated|promise|promises|promised|describe|describes|described|assert|asserts|asserted"

_TEXT_ONLY_VERB = rf"(?:{_TEXT_ONLY})"
_SAYING_VERB = rf"(?:{_TEXT_ONLY}|{_NEEDS_A_PROSE_SUBJECT})"

#: The gap between the noun and its verb stays inside one clause. Past it the verb's subject may be the code.
_TIGHT = r"[^.,;:\n\u2014-]{0,24}?"

BANDS: tuple[Band, ...] = (
    Band(
        name="prose-narrates-prose",
        regex=rf"\b(?:this|the|that|its|an?)\s+{_NOUN_GAP}{_PROSE_NOUN}\b{_TIGHT}\b(?:used to|no longer|previously|once)\s+{_SAYING_VERB}\b",
        why="A comment whose subject is a previous comment. Deleting it loses nothing about the code.",
    ),
    Band(
        # A comment may cite what other prose said. This matches only when it also calls that prose wrong.
        name="prose-narrates-prose",
        regex=(
            rf"\b(?:this|the|that)\s+{_NOUN_GAP}{_PROSE_NOUN}\b{_TIGHT}"
            r"\b(?:said|claimed|asserted|promised|advertised|implied|described)\b"
            r"[^.\n]{0,120}?"
            r"\b(?:wrong|false|otherwise|the opposite|incorrect|misleading|never true|until\s+20\d\d-\d\d-\d\d)\b"
        ),
        why="A comment whose subject is a previous comment. Deleting it loses nothing about the code.",
    ),
    Band(
        name="prose-was-wrong",
        regex=(
            rf"\b(?:this|the|that|above|preceding)\s+{_NOUN_GAP}{_PROSE_NOUN}\b{_TIGHT}"
            r"\b(?:was|were|is|are)\s+"
            r"(?:wrong|false|a lie|incorrect|misleading|stale|outdated|out of date|corrected|rewritten|reworded|amended|superseded)\b"
        ),
        why="A verdict on a previous comment. The estate REWRITES falsified prose; it does not annotate that it was false.",
    ),
    Band(
        name="prose-was-wrong",
        regex=(
            r"\b(?:an? earlier|an? previous|the previous|the old|a prior|the prior)\s+(?:version|revision|draft)\s+of\s+"
            rf"(?:this|the)\s+{_NOUN_GAP}{_PROSE_NOUN}\b"
        ),
        why="A verdict on a previous comment. The estate REWRITES falsified prose; it does not annotate that it was false.",
    ),
    Band(
        name="used-to-say",
        regex=rf"\b(?:used to|no longer|previously)\s+{_TEXT_ONLY_VERB}\b",
        why="Only text says, claims, implies or cites. This narrates a previous revision of the prose whatever its subject.",
    ),
)

_COMPILED: tuple[tuple[Band, re.Pattern[str]], ...] = tuple((b, re.compile(b.regex, re.IGNORECASE)) for b in BANDS)


class Finding(BaseModel):
    """One banned line."""

    path: str
    line: int
    band: str
    why: str
    text: str

    def render(self) -> str:
        return f"{self.path}:{self.line}: [{self.band}] {self.text.strip()[:140]}\n    {self.why}"


class Change(BaseModel):
    """A file and the line numbers a diff ADDED to it."""

    path: str
    added: set[int] = Field(default_factory=set)


def _prose_lines_by_tokenize(source: str) -> set[int] | None:
    """Exact comment + docstring line numbers, or None when the source will not parse."""
    marked: set[int] = set()
    try:
        tokens = list(tokenize.generate_tokens(io.StringIO(source).readline))
    except tokenize.TokenError, SyntaxError, IndentationError, ValueError:
        return None
    previous = token.INDENT  # start of file: a leading string is the module docstring
    for tok in tokens:
        is_docstring = tok.type == token.STRING and previous in (token.NEWLINE, token.INDENT, token.DEDENT)
        if tok.type == token.COMMENT or is_docstring:
            marked.update(range(tok.start[0], tok.end[0] + 1))
        if tok.type not in (token.NL, token.COMMENT):
            previous = tok.type
    return marked


def _prose_lines_by_prefix(source: str, markers: tuple[str, ...]) -> set[int]:
    """The lines that open with a comment marker. A line inside a `/* … */` block that starts with no `*` is missed."""
    return {i for i, text in enumerate(source.splitlines(), start=1) if text.lstrip().startswith(markers)}


def prose_lines(path: str, source: str) -> set[int]:
    suffix = Path(path).suffix
    if suffix in PYTHON_SUFFIXES:
        exact = _prose_lines_by_tokenize(source)
        return exact if exact is not None else _prose_lines_by_prefix(source, ("#",))
    if suffix in PREFIX_COMMENT_SUFFIXES:
        return _prose_lines_by_prefix(source, ("//", "*", "/*", "<!--"))
    if suffix in HASH_COMMENT_SUFFIXES or Path(path).name in HASH_COMMENT_NAMES:
        return _prose_lines_by_prefix(source, ("#",))
    return set()


def is_gated(path: str) -> bool:
    p = Path(path)
    if path in EXEMPT_PATHS:
        return False
    if SKIP_DIR_PARTS & set(p.parts):
        return False
    return bool({p.suffix} & (PYTHON_SUFFIXES | PREFIX_COMMENT_SUFFIXES | HASH_COMMENT_SUFFIXES)) or p.name in HASH_COMMENT_NAMES


def scan_source(path: str, source: str, only_lines: set[int] | None = None) -> list[Finding]:
    """Findings for `source`, on `only_lines` when given. A phrase may wrap, so each line is matched with the one after it."""
    if not is_gated(path):
        return []
    lines = source.splitlines()
    prose = prose_lines(path, source)
    findings: list[Finding] = []
    candidates = sorted(prose if only_lines is None else prose & only_lines)
    for number in candidates:
        text = lines[number - 1]
        window = text
        if number + 1 in prose and number + 1 <= len(lines):
            window = f"{text.rstrip()} {lines[number].strip().lstrip('#*/ ')}"
        for band, pattern in _COMPILED:
            match = pattern.search(window)
            if match is None:
                continue
            # A match that starts on the next line is reported there.
            if match.start() >= len(text.rstrip()):
                continue
            findings.append(Finding(path=path, line=number, band=band.name, why=band.why, text=text))
            break
    return findings


def _git(*args: str) -> str:
    git = shutil.which("git")
    if git is None:
        msg = "git is not on PATH; the gate reads its change set from the repository"
        raise RuntimeError(msg)
    return subprocess.run((git, *args), cwd=REPO_ROOT, capture_output=True, text=True, check=True).stdout  # noqa: S603


def _diff(*operands: str) -> str:
    """`git diff` with no context lines and the `a/` and `b/` prefixes, whatever the user's git configuration says."""
    return _git("diff", *operands, "--unified=0", "--no-color", "--no-ext-diff", "--src-prefix=a/", "--dst-prefix=b/")


_HUNK = re.compile(r"^@@ -\d+(?:,\d+)? \+(\d+)(?:,(\d+))? @@")


def parse_diff(diff: str) -> list[Change]:
    """Added line numbers per file from a `--unified=0` diff."""
    changes: dict[str, Change] = {}
    current: Change | None = None
    for raw in diff.splitlines():
        if raw.startswith("+++ b/"):
            path = raw[6:]
            current = changes.setdefault(path, Change(path=path))
            continue
        if raw.startswith("+++ /dev/null"):
            current = None
            continue
        if current is None:
            continue
        hunk = _HUNK.match(raw)
        if hunk is not None:
            start = int(hunk.group(1))
            count = int(hunk.group(2) or 1)
            current.added.update(range(start, start + count))
    return [c for c in changes.values() if c.added]


def _content(path: str, *, staged: bool) -> str | None:
    if staged:
        try:
            return _git("show", f":{path}")
        except subprocess.CalledProcessError:
            return None
    disk = REPO_ROOT / path
    if not disk.is_file():
        return None
    return disk.read_text(encoding="utf-8", errors="replace")


def scan_changes(diff: str, *, staged: bool) -> list[Finding]:
    findings: list[Finding] = []
    for change in parse_diff(diff):
        if not is_gated(change.path):
            continue
        source = _content(change.path, staged=staged)
        if source is None:
            continue
        findings.extend(scan_source(change.path, source, only_lines=change.added))
    return findings


def scan_untracked() -> list[Finding]:
    """Findings in every line of each untracked file git does not ignore."""
    findings: list[Finding] = []
    for path in _git("ls-files", "--others", "--exclude-standard").splitlines():
        source = _content(path, staged=False)
        if source is not None:
            findings.extend(scan_source(path, source))
    return findings


def scan_tree() -> list[Finding]:
    """Findings in every tracked file, for `--report`."""
    findings: list[Finding] = []
    for path in _git("ls-files").splitlines():
        if not is_gated(path):
            continue
        source = _content(path, staged=False)
        if source is None:
            continue
        findings.extend(scan_source(path, source))
    return findings


def main(argv: list[str] | None = None) -> int:
    args = _parse_args(argv)
    if args.report:
        return _report()
    findings = _gated_findings(args)
    if findings is None:
        return 2
    if not findings:
        return 0
    return _refuse(findings)


def _parse_args(argv: list[str] | None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--staged", action="store_true", help="gate the staged diff (the pre-commit entry point)")
    mode.add_argument("--worktree", action="store_true", help="gate every uncommitted change against HEAD, untracked files whole")
    mode.add_argument("--base", metavar="REF", help="gate this branch's added lines against REF's merge-base")
    mode.add_argument("--paths", nargs="+", metavar="FILE", help="gate whole files (a newly added file has no base to diff)")
    mode.add_argument("--diff", metavar="FILE", help="gate the added lines of a `git diff --unified=0` in FILE, against the files on disk")
    mode.add_argument("--report", action="store_true", help="ADVISORY whole-tree count; always exits 0")
    return parser.parse_args(argv)


def _report() -> int:
    """Print every match in the tree. Always 0."""
    findings = scan_tree()
    for finding in findings:
        print(finding.render())
    print(f"\n{len(findings)} pre-existing line(s) match. ADVISORY ONLY — the rule is forward-only and these are not gated.")
    return 0


def _gated_findings(args: argparse.Namespace) -> list[Finding] | None:
    """The matches on the lines the mode gates, or None when a named file or merge-base does not exist."""
    if args.diff:
        return _diff_file_findings(Path(args.diff))
    if args.paths:
        missing = [path for path in args.paths if not Path(path).is_file()]
        if missing:
            print(f"no such file: {', '.join(missing)} — a gate asked about a file it cannot read has judged nothing.", file=sys.stderr)
            return None
        findings = []
        for path in args.paths:
            resolved = Path(path).resolve()
            relative = str(resolved.relative_to(REPO_ROOT)) if resolved.is_relative_to(REPO_ROOT) else path
            findings.extend(scan_source(relative, resolved.read_text(encoding="utf-8", errors="replace")))
    elif args.staged:
        findings = scan_changes(_diff("--cached"), staged=True)
    elif args.worktree:
        findings = [*scan_changes(_diff("HEAD"), staged=False), *scan_untracked()]
    else:
        try:
            base = _git("merge-base", "HEAD", args.base).strip()
        except subprocess.CalledProcessError:
            print(f"cannot resolve a merge-base against {args.base!r} — fetch it, or name a ref this clone has.", file=sys.stderr)
            return None
        findings = scan_changes(_diff(base), staged=False)
    return findings


def _diff_file_findings(changes: Path) -> list[Finding] | None:
    """The matches on the lines a diff file adds, for a CI lane whose tree has no `.git`. The file has the shape `_diff` gives."""
    if not changes.is_file():
        print(f"no such diff: {changes} — a gate handed no change set has judged nothing.", file=sys.stderr)
        return None
    return scan_changes(changes.read_text(encoding="utf-8", errors="replace"), staged=False)


def _refuse(findings: list[Finding]) -> int:
    """Print each finding and how to rewrite it. Always 1."""
    print(f"Comment rule violated — {len(findings)} new line(s) narrate the PROSE rather than the code.", file=sys.stderr)
    print(f"Rule: {RULE_DOC}\n", file=sys.stderr)
    for finding in findings:
        print(finding.render(), file=sys.stderr)
    print("\nRewrite the sentence to state what is true now. If the past shape is the REASON for the", file=sys.stderr)
    print("present one, say that about the CODE ('the old order built the whole list before capping'),", file=sys.stderr)
    print("not about the comment ('this line used to say').", file=sys.stderr)
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
