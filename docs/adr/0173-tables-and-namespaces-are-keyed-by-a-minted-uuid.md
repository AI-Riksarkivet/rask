# 0173. Every table and namespace is keyed by a uuid the catalog mints; no name reaches a storage path, a credential's policy or an FGA object (2026-10-21)

**Status:** accepted, amended by [ADR 0230](0230-the-catalogs-governance-records-live-in-postgres.md) (a location's claim and the
records keyed by a uuid are rows of the catalog's database, and a change of a name is a step owed on the table's row) and by
[ADR 0231](0231-the-catalog-keeps-provenance-and-the-lakehouse-runs-no-lineage-service.md) (provenance is the catalog's). Refines
[ADR 0097](0097-one-dataset-location-has-one-holder-and-the-purge-spares.md).

## Context

Kept as a key, a table's name is copied into three strings, each with its own escaping rules, and each copy breaks for a name
holding a non-ASCII character, `%` or a space:

- **The storage path.** pylance's `dir` backend places a table at `<hash>_<object_id>` with the name verbatim, while
  `describe_table` answers the location percent-encoded, so a reader that compares one spelling misreads the other.
- **The credential's policy.** A vend scoped to the encoded prefix covers none of the table's bytes, and a long name does not fit
  the 2,048 bytes of an STS session policy at all.
- **The FGA object.** OpenFGA refuses an object id holding whitespace.

Owner's choice: keep names free, and take them out of every key.

The namespace spec identifies an object by its names, unique within the parent
(`lance_docs/ns_catalog/namespace/object-relationship.md`), and leaves a created table's location to the implementation
(`lance_docs/ns_catalog/spec.yaml`, CreateTable and DeclareTable). A Lance table carries no identity of its own: it is anchored at
the location where it was created (`lance_docs/lance/format/table/layout.md`), and shallow clones and branches reference other
roots by path, so a rename that moved bytes would break them.

## Decision

1. **Terms** (`CONTEXT.md`): a **Name** is the spec's identifier; a **Table uuid** and a **Namespace uuid** are the keys the catalog
   mints; a **Location** is where a table's bytes live; a **Location claim** records which table holds a location.
2. **Lifetime.** A table's uuid is minted when it is created, declared or registered, a namespace's when it is created. A rename, a
   recoverable drop followed by undrop, and a table's `create?mode=Overwrite` keep it. Re-creating a dropped name, registering a
   location again after its table was destroyed or deregistered, and a namespace's Overwrite mint a new one, so nothing granted to
   the old object reaches the new one.
3. **Scope.** Tables and namespaces only. Projects and warehouses keep their ids under the control-id rule (`CONTROL_ID_PATTERN`);
   branch and tag names keep Lance's own rules.
4. **Names.** Two names are the same only when they are equal exactly, case included.
   - A segment is Unicode NFC text of 1 to 255 characters holding no `$` (the delimiter), `+`, `/`, control character, or leading or
     trailing whitespace. A whole identifier holds at most 2,048 bytes of UTF-8. Any other is refused 400 before a permission is
     asked, and never rewritten.
   - A name being given also holds no bidirectional control, and no invisible character but the joiners Persian and Indic text
     need (`catalog.core.display_text`). A name that already stands is reached whatever it holds.
   - The catalog reads a `+` in the `{id}` path as a space, as pylance's Rust client sends one, so no name can hold a literal `+`.
   - A top-level namespace name keeps the control-id rule, because it is the id of the warehouse it lies in.
   - The delimiter is the spec's `$`. No setting changes it, and a request naming another is refused.
5. **Locations.** A table the catalog creates or declares lives in a namespace, at `<warehouse root>/<table uuid>`, a random v4 uuid
   with no suffix.
   - Declare follows the `dir` catalog's own DeclareTable steps with the catalog choosing the location: it writes the
     `.lance-reserved` marker there and records the row through RegisterTable's relative location. Create is that declaration plus
     the Lance SDK writing the data. The backend's own DeclareTable refuses any location but one that carries the name.
   - A registered table keeps the location its registrar named. The register door refuses a location in a uuid-shaped directory
     directly under a warehouse root, which is the catalog's own layout. The catalog's own re-registers (rename, undrop) are exempt.
6. **Where a uuid lives.** A table's uuid is its row's, the claim on its location, which create, declare and register take and which
   stands until the table ends: through a rename, and through a recoverable drop. A namespace's uuid is its `rask.uuid` property, in
   the namespace's own `__manifest` row (`lance_docs/ns_catalog/catalog/dir/index.md`).
7. **Resolution and races.** Every door resolves a name to its uuid and location once, checks FGA on the uuid and acts on the
   location it resolved, never resolving the name again. A drop, an undrop, a rename and a deregister each move the row's revision,
   and a door that finds it moved answers 409.
   - A rename holds the location until the table is whole under its new name, so a register, drop, deregister or cascade that meets
     it is refused. A rename into another namespace moves the table's `parent` edge before its name, so nobody the move shuts out
     reads the table under its new name.
   - A cascade resolves each table it listed again before removing it. It skips one that has left the name, and answers 409 where
     another table took it.
   - A refused request changes nobody's access.
8. **Keys.** FGA objects are `table:<uuid>` and `namespace:<uuid>`, and the parent and child edges join uuids. Every record the
   catalog keeps for an object is keyed by its uuid, but for a table's base record and a clone's ending, which outlive the table's
   row and are keyed by its location (ADR 0230 §1). A rename moves no grant and no record, except the edges to the namespace it
   leaves and the one it enters.
   - **The grants are written before the object.** An object holding no tuple denies every principal, its creator included. A door
     that makes a table writes its grants (an owner where a person made it, and its edges) once the table's row records the uuid and
     before `__manifest` records the name. A namespace's create writes its owner and `parent` edge before the namespace.
   - A door that fails undoes the object first and takes the grants back once it is gone. The drift repair revokes the grants of a
     table only when no row records its uuid.
9. **Undrop.** A name is free once its object is dropped. Undrop and the tasks door stay addressed by name, and when several trashed
   objects held one name the door answers 409 listing their uuids and deadlines, and the caller names one (`?uuid=`).
10. **Events.** Every lineage and control event carries the table's and its namespace's uuids beside their names. Provenance and
    every check on a table an event names key on the uuid, and `lineage.dataset_id` holds it. OpenLineage dataset names stay names.
11. **API.** Every spec and management door stays addressed by name and resolves the uuid on the server. DescribeTable and
    DescribeNamespace answer the uuid as a read-only `rask.uuid` property, and no caller may set a `rask.*` key. Grant, review and
    event responses carry the uuid and the name. The estate admin's raw tuples door speaks `table:<uuid>`.
12. **Cutover.** An estate is rebuilt from git and seeded through the doors. No re-key code exists.
13. **Upstream.** The backend's gaps (a declared location it chose itself, RegisterTable properties dropped, no rename, extension
    columns of `__manifest` dropped) are not reported to Lance.

## Consequences

- A catalog-made table's directory is `<uuid>` and not the `dir` catalog's `<hash>_<object_id>`. It keeps that hash's throughput,
  re-create safety and uniqueness and loses "aids debugging". Every V2 reader still finds the table through its row's `location`.
- Maintenance names a catalog-made table only through `__manifest`, since no name parses out of a uuid directory.
- A registered table keeps its registrar's location, so its readers still decode the location they compare.

## Considered options

- **Refuse such names at every door**, as lancedb does: the owner keeps names free.
- **Keep the uuid in a `__manifest` column**, the documented extension point: pylance's own writes drop the column. The row's
  `metadata` properties are dropped by RegisterTable, which rename and undrop use.
- **Keep the uuid inside the dataset:** the spec keeps business properties "outside Lance context".
- **`<root>/<hash>_<uuid>`, or a time-ordered v7 uuid:** the hash adds nothing in front of a random uuid, and v7 uuids made together
  share a key prefix.
- **Address the management doors by uuid:** two addressing schemes beside the spec's.
- **Compare names case-insensitively, or normalize them to NFC:** the catalog would answer a name the client never sent.
- **Undrop the most recently dropped table of a name, or refuse a second recoverable drop of it:** the first can restore a table the
  caller did not mean, and the second blocks dropping a re-created table.
- **Keep names alone in events and resolve them at check time:** history splits at a rename, and the old name resolves to nothing or
  to another table.
- **Link a table on a registration that is refused:** a refused request would change who reads the table.
