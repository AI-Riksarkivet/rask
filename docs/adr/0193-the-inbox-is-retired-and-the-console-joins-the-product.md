# 0193. The lakehouse runs no inbox, and the console joins the product (2026-11-06)

**Status:** accepted. It also holds what still binds from the deleted ADR 0190: the events' targeting contract.

## Context

Deleting a notifications inbox changes no table, version, grant or event, so by the removal test it is a client. The namespace
spec defines no event or notification surface, so how a person is told is the implementation's, and the contract the
lakehouse's events carry is rask's own.

A console shipped apart from the product leaves an install of the product with no UI.

## Decision

1. **The lakehouse emits signed events and runs no notifier.** Its events carry targeting fields for any notifier a client
   builds (`docs/COMMIT-EVENTS.md` § Telling people). Whom an event concerns is decided where it is emitted: a state change that
   names nobody is undeliverable.
2. **The bus keeps a client's consumer.** The stream Job marks each consumer this release declares and removes only a marked one
   git no longer declares.
3. **The product chart renders the console** (`chart/templates/console.yaml`, `console.enabled`, on by default). Its pod runs
   under a ServiceAccount with no token mounted, since the console calls no door as itself. The browser boots from
   `/config.json`, which the chart renders from the deployment's issuer and the console's own public client. The chart adds the
   audience scope every governed door requires, so no value can drop it. The console serves `/`, and the longer `/api/*`
   prefixes keep winning.
4. **The bell is a browser-side log of the reader's own writes**, each with its outcome. It is kept in `sessionStorage` under the
   signed-in principal, at most 100 entries and none older than 24 h, and is cleared at sign-out. Reads are not logged, since a
   read's failure renders on its own page.
5. **What the release stops declaring stops admitting anyone.** The development secret store's seed deletes each login role and
   policy no rendered document names. On a platform's bus and secret store, their operator does the same.
6. **This repository hosts no client** (owner: "Console in product"), and ships no application factory for one. A client is an
   outside tool on the public doors and events, and builds its own app.

## Consequences

- The bell shows nothing another person did, and nothing the lakehouse did on its own. A run that wrote a table the reader may
  read, or a grant made to them, reaches them only through a notifier a client builds.
- An event's promise is what the lakehouse emits: each grant names the person it concerns, and each run names its tables by
  uuid. It does not say who was told.

## Considered options

- **The inbox in a repository of its own:** rejected by the owner. The events and their contract already serve any notifier.
- **The console as a development release beside the product:** an install of the product would have no UI.
- **The bell's log in `localStorage`:** it outlives the tab and the sign-out, so the next person on the same browser profile
  would find the previous person's actions.
- **An application factory for clients:** nothing here would run it, and a client building on it would couple its boot to the
  lakehouse's release.
