# 0224. The library holds what two services share, and imports no service (2026-11-20)

**Status:** accepted; amends [ADR 0199](0199-nats-is-the-one-bus-and-the-design-review-reopens-eight-decisions.md) decision 3 (ten
subpackages in one linear order).

## Context

`packages/lakehouse` is the one library the lakehouse's services are built from. Ten subpackages named after another catalog's
directories, in one linear order, do not fit rask's import graph: many imports have to be cut first, most of them because one group
would hold primitives that everything below it imports. The library's graph has no cycle, and every service reaches every heavy
dependency through it, so a split decides where code is read and which way it may import, and nothing about what a service loads.

## Decision

1. **The split follows rask's own import graph**, not another product's directory names.
2. **A module one service alone uses lives in that service.** One that a single service imports stays in the library only where it is
   shared by design: a vocabulary every plane reads, or a module path a published contract names.
3. **Two rules that answer differently are two modules.** Maintenance's reading of a failed pass and the library's reading of a
   failed commit classify some of the same texts differently, so neither is a copy of the other.
4. **The library imports no service**, by any chain.
5. **The rest is grouped by job, one concern per commit.** A module joins a group when its job is the group's and the group and the
   rest still import in one direction: the graph is necessary, the job decides. Each group's modules declare `__all__`, and a
   package's `__init__` re-exports nothing, so every importer names the defining module.

The groups, each held by a contract in `.importlinter`:

| Group | Its job | Who may import it, or what it may import |
| --- | --- | --- |
| `service_app` | the factory every service boots from and the request layers only it installs | imported by the services only |
| `events` | what the services publish and take on the bus | imported by the services only |
| `governed` | who a caller is, what it may do, and the trail of both | imported by the services and its named users; reaches neither the events nor the store, but for the outage rule |
| `storage` | how a process reaches its object store and holds its session | imports its named dependencies only |
| `process` | what a running process is and says about itself: loops, drain, probes, trace, logs | imports only the probe's body |
| `problems` | how a service answers an error | imports only the trace id and the store's outage rule |
| `lancekit` | how every service reads and judges a Lance table | imports nothing else in the library |
| `database` | the catalog's database as a process opens it | imports only the process and the spec's answers |
| `records` | the governance records two services read | imports only its named imports of the groups beneath it |

What is a leaf of one job alone stays at the top of the library.

**The authorization client is one module per job** inside `governed`: `fga_model`, `fga_ids`, `fga_resilience`, `fga_provision`,
`fga_reads` and `fga_writes`, importing one way under a contract of their own.

**Each service holds its own direction** as an exhaustive `layers` contract in its `pyproject.toml`: the catalog
`main | schema | migrations` over `api` over `services` over `schemas` over `core`, and maintenance `worker` over `runtime` over
`services` over `core`. A new top-level module names its layer before the contract passes.

## Consequences

- A module's logger is named by its path, so moving one renames its records. Meters are named by hand and do not move.
- A test that replaces a name patches it on the module that reads it.

## Considered options

- **The name `runtime` for the process:** maintenance has a `runtime` module of its own, and the two would read as one.
- **`errors` or `exceptions` for the problems:** they read as the standard library's, and the store has an `errors` module.
- **`registries` or `control_records` for the records:** some of the modules hold no registry, and the catalog has a module of the
  second name.
- **A `governed/fga/` subpackage, or keeping one `fga` module that re-exports:** the prefix says at each call site which job is
  meant. A kept `fga` would hold copies of the names it imports, so a test could patch one no caller reads.
