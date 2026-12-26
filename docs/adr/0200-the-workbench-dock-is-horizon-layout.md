# 0200. The workbench's dock is horizon-layout (2026-11-11)

**Status:** accepted, amended by [ADR 0223](0223-the-console-takes-its-design-system-from-the-ui-repository.md) (the design
system draws the dock over horizon-layout, which the console pins with no patch).

## Context

The workbench (`/workbench`) lets a reader arrange panels, and keyboard control is a reason to have a dock at all. dockview ships
its keyboard modules from 8.x in a separately licensed package, and its 7.x line gets no more fixes.

horizon-layout is MIT, headless and small, with keyboard control built in and a layout that is one plain object. It renders only
the active tab, so a panel is destroyed when it is hidden, moved, maximized over or popped out.

## Decision

- **The workbench's dock is horizon-layout**, pinned exactly, drawn by the design system's `@ui-kit/core/dock`. The panels, the
  named views and where they are kept are the console's own (`frontend/console/src/lib/dock/`).
- **A panel keeps nothing in component state that must survive a remount.** Its data lives in a module or a shared read. Its
  scroll position and view state reset.
- **Saved layouts and named views live in this browser** (owner), in `localStorage` under a digest of the signed-in principal's
  id, never the id itself. They hold panel ids, split points and view names: no token and no lakehouse data. Sign-out does not
  clear them, because a layout is a preference.
- **A stored layout is parsed and validated.** One that fails shows the default with a notice, and nothing is saved over it until
  the reader resets the layout.
- **Popouts are on**, under the page's own CSP.

## Consequences

- There are no floating groups and no context menu.
- A layout follows a person on one browser only.
- horizon-layout is a young dependency with one maintainer. It is small enough to carry in this repository if it stops.

## Considered options

- **Stay on dockview 7:** no fixes after it.
- **dockview 8 with its enterprise package:** keyboard control sits behind a separate licence. Without that package the dock loses
  keyboard control.
- **A dock written here:** horizon-layout is already that size.
