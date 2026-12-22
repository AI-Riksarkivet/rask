# 0114. lance-ns's frontend toolchain and zone directory win (R10, R11, 2026-07-27)

**Status:** accepted, amended by [ADR 0193](0193-the-inbox-is-retired-and-the-console-joins-the-product.md) and
[ADR 0201](0201-the-console-holds-its-api-client-and-graph-views.md) (the console is the one frontend member, so the shared
zone directory is gone).

**Decision.** The frontend is linted with oxlint and formatted with oxfmt, configured in `frontend/.oxlintrc.json` and
`frontend/.oxfmtrc.json`. ESLint and Prettier are not used.

**Why.** Two trees merged with a toolchain each. Keeping both in one workspace makes the shared code obey two formatters.
