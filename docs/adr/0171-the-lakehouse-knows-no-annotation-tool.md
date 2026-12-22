# 0171. The lakehouse knows no annotation tool, and its control lane carries only its own signed events (2026-10-18)

**Status:** accepted. The annotator this record moved out has left the repository
([ADR 0193](0193-the-inbox-is-retired-and-the-console-joins-the-product.md)), so only the lakehouse's side remains here.

Owner: "It works on lance-ns and with rustfs but is not a part of the catalog", and "we should be able to use label studio
as well with our lakehouse".

## Context

The lakehouse is agnostic about tools as it is about modalities, and the test for a shared seam is the same: would it serve
Label Studio unchanged? A tool named in the control vocabulary, the authorization model or the reconcile fails that test,
and a tool admitted to the control lane unsigned makes every event on it forgeable.

## Decision

1. **No lakehouse module knows an annotation tool.** The control vocabulary, the authorization model and maintenance name
   no tool's objects or actions. A tool's project roles and its state are its own.
2. **The control lane carries only the lakehouse's own signed events**, and the catalog verifies each one it reads.
3. **A tool tells a person about work on its own channel.** The lakehouse's events report its own state changes.
4. **A tool reaches data through the catalog's public doors only.** A person's reads and writes go through as that person,
   and a tool's own writes go under a principal onboarded with grants like any other.

## Considered options

- **A public notify door** any client may call. A new product surface that would first need a sender check and protection
  against spam.
- **Annotation tasks as OpenLineage runs.** An assignment is not a run.
- **A generic tool type in the lakehouse's model.** The lakehouse would host its clients' authorization.
- **A store identity of the tool's own for corpus reads.** A tool-wide read of governed bytes outside per-table
  authorization.
