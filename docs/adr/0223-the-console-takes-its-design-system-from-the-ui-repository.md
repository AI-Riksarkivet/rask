# 0223. The console takes its design system from the ui repository (2026-11-20)

**Status:** accepted.

## Context

The design system lives in a repository of its own, `ui`, as `@ui-kit/core`: a Svelte 5, Bits UI and Tailwind 4 library read from
source, for any app that wants the same components and look. A second copy in this repository would drift from it.

## Decision

- **The console depends on `@ui-kit/core` at a full commit sha** in `frontend/console/package.json`, never a branch. The console is
  the frontend workspace's one member.
- **The shell is the console's own code** (`frontend/console/src/lib/shell`), built from the library's components. The library
  draws the bell with its list and the workbench's dock; the console keeps the log and its words, what each panel shows, and where
  layouts and named views are kept.
- **The console owns one copy of each of the library's peers**, `bits-ui` with the library's patch among them.
- **Appearance is the library's**: its Vite plugin serves the boot script, and the console states one set of options.
- **A change the library needs is made in the ui repository** and reaches the console by moving the pin. rask carries no patch of
  it.

## Consequences

- What the console renders with is one sha in git, recorded in `bun.lock` and installed frozen, so an image and a checkout build
  the same tree.
- The library runs under the console's strict CSP: its boot script is a same-origin file, and it evaluates no code at runtime.
- The image build needs network access to fetch the library at the locked commit.
