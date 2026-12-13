import { command, query } from '#lib/reads.svelte.ts';
import { CATALOG_API } from '#lib/upstreams.ts';
import * as v from 'valibot';
import type { components } from '#lib/api/generated/catalog.ts';
import { mirrors } from '#lib/api/mirrors.ts';
import { authorizedFetch, type ApiResult } from '#lib/api/client.ts';
import { parse } from '#lib/api/index.ts';
import {
	DeclareTableResponseSchema,
	DeregisterTableResponseSchema,
	TableDescribeSchema,
	DeleteRowsResponseSchema,
	RenameTableResponseSchema,
	TableLifecycleResponseSchema,
	UpdateRowsResponseSchema,
	type DeclareTableResult,
	fetchTableHistory,
	type DeleteRowsResult,
	type GcBounds,
	type GcPreview,
	type GcRunResult,
	type PartError,
	type TableDetail,
	type TableHistory,
	type TableLifecycleResult,
	type TablesList,
	type UpdateRowsResult,
} from '../catalog';

import { catalogJSON, catalogListing, parsed } from '#lib/doors.ts';
import { childId, parentNamespaceOrNull } from '#lib/api/identifiers.ts';
import { namespaceTables } from '#lib/remote/warehouses.api.ts';
import { PolicyDescribeSchema, PolicyResponseSchema, type Policy } from '#lib/policies.ts';
import { ContractResponseSchema, type ContractResponse } from '../contract';
import { LINEAGE_MAX_DEPTH, TableLineageSchema, type TableLineage } from '../lineage';
import { VersionProvenanceSchema, type VersionProvenance } from '../provenance';
// Transport: the console's catalog door, `#lib/doors`.
// The catalog TABLE-LIFECYCLE plane, declared with `query`/`command`: one named function per door, each
// answering the shared `ApiResult` union, so no call site indexes a door by a client-supplied string.
//
// No confused deputy: these run in the browser and send ONLY the signed-in user's bearer, so the
// catalog's own gate (can_drop / can_write_data / …) is enforced against a real user. An anonymous
// visitor is refused by the catalog's 401, which every caller renders with its own "Sign in to …" copy.
//
// PARSING: the lance-namespace lifecycle contracts (drop/deregister/rename/declare/update/delete) are
// valibot-parsed HERE, and a maintenance policy with `#lib/policies.ts`, the one schema the namespace
// and project pages parse it with too. The other OpenAPI-generated shapes (the detail aggregate's
// other parts, GC, tags, branches, indexes) pass through typed by the generated client: hand-mirroring
// them in valibot would be a second source of truth.
//
// SINGLE-FLIGHT REFRESH, where it pays: the four writes that change WHICH TABLES EXIST
// (declare/drop/deregister/rename) refresh `fetchTables()` in the same flight. The detail aggregate
// is deliberately NOT refreshed by its own writes — every caller of those commands already re-reads
// it through the page's `load()` (that is what makes the version bump visible), so refreshing it
// here would buy nothing and cost a second six-read fan-out per write.
//
// The wire contracts live in `../catalog`, beside the types the components import.

const enc = encodeURIComponent;

/** The generated-shape passthrough: the catalog's OpenAPI type IS the contract for these, so the
 *  payload is handed on with the type the client already used (exactly what the routes did). */
function typedAs<T>(result: ApiResult<unknown>): ApiResult<T> {
	return result.ok ? { ok: true, data: result.data as T } : result;
}

/** A POST-shaped catalog write with a JSON body. */
const post = (path: string, body: unknown): Promise<ApiResult<unknown>> =>
	catalogJSON(path, { method: 'POST', body: JSON.stringify(body ?? {}) });

const TableArg = v.object({ table: v.string() });

// The maintenance-policy body (#50) — every field optional so the caller sends exactly the bounds it
// set, and every bound nullable because the generated `PolicyRequest` says so: an explicit `null` is
// "no bound", which the catalog reads differently from an absent key.
const PolicySchema = v.object({
	compact_enabled: v.optional(v.boolean()),
	compact_interval_hours: v.optional(v.nullable(v.number())),
	retain_versions: v.optional(v.nullable(v.number())),
	retention_days: v.optional(v.nullable(v.number())),
	target_rows_per_fragment: v.optional(v.nullable(v.number())),
});

// #75 GC bounds: both nullable — "any age" / "keep everything" are real answers, not absences.
const GcBoundsSchema = v.object({
	retention_days: v.optional(v.nullable(v.number())),
	retain_versions: v.optional(v.nullable(v.number())),
});

// ── reads ──────────────────────────────────────────────────────────────────────────────────────

/** The catalog's own table registry (#52) — names in `<ns>$<table>` canonical form, every page. */
export const fetchTables = query(async (): Promise<ApiResult<TablesList>> =>
	typedAs<TablesList>(await catalogListing('/v1/table', 'tables')),
);

/** The listings a table coming, going or changing its name changes, re-read in the write's own flight:
 *  the estate's table registry, and the spec's ListTables on the namespace that holds it, which the
 *  sidebar's tree and the namespace page read (only where something read it). */
export function tablesChanged(table: string): void {
	void fetchTables().refresh();
	const namespace = parentNamespaceOrNull(table);
	if (namespace !== null) namespaceTables.refreshIfRead(namespace);
}

/** `TrashEntry` — one recoverable drop, as the table's and namespace's `tasks` doors and the warehouse's
 *  trash listing answer it. Reader-gated at the catalog, so an owner can see the clock they are
 *  racing — a deadline nobody can read is not a safety feature. `expired` is the catalog's own reading
 *  of the deadline, the rule its undrop refuses by. */
export const TrashEntrySchema = mirrors<components['schemas']['TrashEntry']>()(
	v.object({
		kind: v.picklist(['table', 'namespace']),
		id: v.string(),
		uuid: v.string(),
		expired: v.optional(v.boolean(), false),
		location: v.string(),
		dropped_by: v.string(),
		dropped_at: v.string(),
		expires_at: v.string(),
	}),
);
export type TrashEntry = v.InferOutput<typeof TrashEntrySchema>;

/** The table's tasks door answers its recoverable drops beside its last maintenance pass; the console
 *  reads the drops. */
export const fetchTableTasks = query(v.string(), async (table): Promise<ApiResult<TrashEntry[]>> =>
	parsed(
		await catalogJSON(`/management/v1/table/${enc(table)}/tasks`),
		v.pipe(
			v.object({ trash: v.array(TrashEntrySchema) }),
			v.transform((tasks) => tasks.trash),
		),
	),
);

/** How many commits one page of the log reads. */
export const LOG_PAGE_SIZE = 50;

/** #113 one page of the table's commit log, newest first, held per (table, page token): the Versions tab
 *  reads the first page and each older page it is asked for, and its reload and a restore refresh them. A
 *  payload that drifts from the contract rejects, and the holder renders `.error`. The restore's one-off
 *  tip read calls `fetchTableHistory` directly. */
export const fetchTableLog = query(
	v.object({ table: v.string(), pageToken: v.optional(v.string()) }),
	async ({ table, pageToken }): Promise<ApiResult<TableHistory>> =>
		fetchTableHistory(table, LOG_PAGE_SIZE, pageToken),
);

/** The data contract the table holds (ADR 0212), read at `can_get_metadata`; `contract` is null for a
 *  table that holds none. Setting one is the owner's, at the catalog's `contract/set` door. */
export const fetchTableContract = query(
	v.string(),
	async (table): Promise<ApiResult<ContractResponse>> =>
		parsed(
			await catalogJSON(`/management/v1/table/${enc(table)}/contract/describe`, { method: 'POST' }),
			ContractResponseSchema,
		),
);

/** What the table was written from (`upstream`) or what was written from it (`downstream`), within
 *  `depth` links, as the catalog answers the reader: each other table judged on its own grant, read at
 *  `can_get_metadata` on the table (ADR 0231). */
export const fetchTableLineage = query(
	v.object({
		table: v.string(),
		direction: v.picklist(['upstream', 'downstream']),
		depth: v.pipe(v.number(), v.integer(), v.minValue(1), v.maxValue(LINEAGE_MAX_DEPTH)),
	}),
	async ({ table, direction, depth }): Promise<ApiResult<TableLineage>> =>
		parsed(
			await catalogJSON(`/management/v1/table/${enc(table)}/${direction}?depth=${depth}`),
			TableLineageSchema,
		),
);

/** The commit the catalog recorded behind `version` of the table on `branch` (absent for main): its
 *  author, job, run, time and the tables it declared it read, read at `can_get_metadata` (ADR 0231).
 *  A version it recorded no commit of answers 404 `TableVersionNotFoundError` (`noRecordedCommit`). */
export const fetchVersionProvenance = query(
	v.object({
		table: v.string(),
		version: v.pipe(v.number(), v.integer(), v.minValue(0)),
		branch: v.optional(v.string()),
	}),
	async ({ table, version, branch }): Promise<ApiResult<VersionProvenance>> => {
		const params = new URLSearchParams({ version: String(version) });
		if (branch !== undefined) params.set('branch', branch);
		return parsed(
			await catalogJSON(`/management/v1/table/${enc(table)}/provenance?${params.toString()}`),
			VersionProvenanceSchema,
		);
	},
);

/** Recover a dropped table from the trash (#75). Owner-gated at the catalog; a 404 means the grace
 *  period expired or the drop purged its bytes — genuinely unrecoverable, and the UI says so rather
 *  than pretending. Single-flights the table list so the recovered table reappears. */
export const undropTable = command(
	({ table }) => `Undrop table ${table}`,
	// `uuid` names one trashed table where several held the name; without it the door restores the
	// one dropped under it, or answers 409 listing each.
	v.object({ table: v.string(), uuid: v.optional(v.string()) }),
	async ({ table, uuid }): Promise<ApiResult<unknown>> => {
		const query = uuid === undefined ? '' : `?uuid=${enc(uuid)}`;
		const res = await catalogJSON(`/management/v1/table/${enc(table)}/undrop${query}`, {
			method: 'POST',
		});
		if (res.ok) {
			// BOTH reads, and the detail one is load-bearing: the page offering Undrop is showing a CACHED
			// 404 for this very table, so refreshing only the list left the recovered table still rendering
			// as not registered until a hard reload — seen in the browser, not reasoned about.
			tablesChanged(table);
			void fetchTableDetail({ table }).refresh();
		}
		return res;
	},
);

/** The detail aggregate for the table page (schema/stats/tags/branches/indexes/policy): five
 *  POST-shaped catalog reads fanned out from one call.
 *
 *  Absence vs failure is kept distinct per part: a part's 404 becomes `null`, and so does the
 *  policy's `set: false` (none is set); any other failure becomes `{ error: status }`, and for the
 *  policy so do a 404 (the table went since its describe) and an answer that fails its schema
 *  (502), so the page renders "unavailable" instead of an affirmative "no policy" that would invite
 *  an overwriting write. `describe` gates the whole page: its status IS the page's status. */
export const fetchTableDetail = query(
	TableArg,
	async ({ table }): Promise<ApiResult<TableDetail>> => {
		const base = `${CATALOG_API}/v1/table/${enc(table)}`;
		// The policy is rask's, so it is served under the management mount, not the spec's `/v1`.
		const management = `${CATALOG_API}/management/v1/table/${enc(table)}`;
		// The response itself, not the JSON door's result: the per-part 404→null / 5xx→{error} mapping
		// below reads each part's status.
		const read = (path: string, at: string = base) =>
			authorizedFetch(`${at}/${path}`, { method: 'POST' });
		const part = async (res: Response): Promise<unknown> => {
			if (res.ok) return res.json();
			return res.status === 404 ? null : { error: res.status };
		};
		// A listing part reads every page: the catalog answers a page and a token that continues it.
		const listing = async (path: string, key: string): Promise<unknown> => {
			const answer = await catalogListing(`/v1/table/${enc(table)}/${path}`, key, {
				method: 'POST',
			});
			if (answer.ok) return answer.data;
			return answer.status === 404 ? null : { error: answer.status };
		};
		const policyPart = async (res: Response): Promise<Policy | PartError | null> => {
			if (!res.ok) return { error: res.status };
			const answer = v.safeParse(PolicyDescribeSchema, await res.json());
			if (!answer.success) return { error: 502 };
			return answer.output.set ? answer.output : null;
		};
		try {
			const describe = await read('describe?load_detailed_metadata=true&with_table_uri=true');
			if (!describe.ok) {
				let detail = `catalog answered ${describe.status}`;
				try {
					const body: unknown = await describe.json();
					if (body && typeof body === 'object' && 'detail' in body) detail = String(body.detail);
				} catch {
					/* a non-JSON error body keeps the status-line detail */
				}
				return { ok: false, status: describe.status, detail };
			}
			// A drift from the describe contract throws here and answers the 502 below.
			const described = parse(TableDescribeSchema, await describe.json());
			// A declared table holds no dataset, and every door that reads one answers it 404
			// ("table has no readable dataset at its declared location"). The describe says so itself,
			// so none of them is asked.
			if (described.is_only_declared === true) {
				return {
					ok: true,
					data: {
						describe: described,
						stats: null,
						tags: null,
						branches: null,
						indexes: null,
						policy: null,
						declared: true,
					},
				};
			}
			const [stats, tags, branches, indexes, policy] = await Promise.all([
				read('stats').then(part),
				listing('tags/list', 'tags'),
				listing('branches/list', 'branches'),
				listing('index/list', 'indexes'),
				read('policy/describe', management).then(policyPart),
			]);
			return {
				ok: true,
				data: {
					describe: described,
					stats,
					tags,
					branches,
					indexes,
					policy,
					// #78 format is a fixed property of this catalog: it stores Lance datasets ONLY
					// (columnar, self-describing, versioned), pinned to storage format 2.2 at create
					// (services/tables/creation.py data_storage_version="2.2"). Surfaced so the one supported format is
					// discoverable, and the create path 400s a client that tries to select another.
					format: { name: 'Lance', storage_version: '2.2' },
				} as TableDetail,
			};
		} catch (err) {
			return { ok: false, status: 502, detail: String(err) };
		}
	},
);

/** #75 dry-run GC — the versions reclaimable under these bounds + the tags protecting others.
 *  Owner-gated (can_drop). A POST at the catalog, a READ here: it never mutates. */
export const previewMaintenance = query(
	v.object({ table: v.string(), bounds: GcBoundsSchema }),
	async ({ table, bounds }: { table: string; bounds: GcBounds }): Promise<ApiResult<GcPreview>> =>
		typedAs<GcPreview>(
			await post(`/management/v1/table/${enc(table)}/maintenance/preview`, bounds),
		),
);

// ── maintenance + policy writes ────────────────────────────────────────────────────────────────

/** Maintenance-policy set (#50 UI) — idempotent replace, owner-gated by the catalog (can_drop). */
export const setTablePolicy = command(
	({ table }) => `Set the maintenance policy of table ${table}`,
	v.object({ table: v.string(), policy: PolicySchema }),
	async ({ table, policy }): Promise<ApiResult<Policy>> =>
		parsed(
			await post(`/management/v1/table/${enc(table)}/policy/set`, policy),
			PolicyResponseSchema,
		),
);

/** Maintenance-policy delete — idempotent removal, same owner gate. */
export const deleteTablePolicy = command(
	({ table }) => `Remove the maintenance policy of table ${table}`,
	TableArg,
	async ({ table }): Promise<ApiResult<{ status: string }>> =>
		typedAs<{ status: string }>(
			await catalogJSON(`/management/v1/table/${enc(table)}/policy/delete`, { method: 'POST' }),
		),
);

/** #75 reclaim old versions on demand (destructive; tag-pinned versions exempt). Owner-gated. */
export const runMaintenance = command(
	({ table }) => `Reclaim old versions of table ${table}`,
	v.object({ table: v.string(), bounds: GcBoundsSchema }),
	async ({ table, bounds }: { table: string; bounds: GcBounds }): Promise<ApiResult<GcRunResult>> =>
		typedAs<GcRunResult>(await post(`/management/v1/table/${enc(table)}/maintenance/run`, bounds)),
);

// ── version refs: tags, branches, restore ──────────────────────────────────────────────────────

/** #64 name (tag) a Lance version. Writer-gated (can_create_tag). */
export const createTableTag = command(
	({ table, tag, version }) => `Tag version ${version} of table ${table} as ${tag}`,
	v.object({ table: v.string(), tag: v.string(), version: v.number() }),
	async ({ table, tag, version }): Promise<ApiResult<unknown>> =>
		post(`/v1/table/${enc(table)}/tags/create`, { tag, version }),
);

/** #74 delete a tag (writer-gated). */
export const deleteTableTag = command(
	({ table, tag }) => `Delete tag ${tag} of table ${table}`,
	v.object({ table: v.string(), tag: v.string() }),
	async ({ table, tag }): Promise<ApiResult<unknown>> =>
		post(`/v1/table/${enc(table)}/tags/delete`, { tag }),
);

/** #74 move a tag to another version (owner-gated can_update_tag). */
export const moveTableTag = command(
	({ table, tag, version }) => `Move tag ${tag} of table ${table} to version ${version}`,
	v.object({ table: v.string(), tag: v.string(), version: v.number() }),
	async ({ table, tag, version }): Promise<ApiResult<unknown>> =>
		post(`/v1/table/${enc(table)}/tags/update`, { tag, version }),
);

/** #74 create a branch from a version (owner-gated can_create_branch). */
export const createTableBranch = command(
	({ table, name }) => `Create branch ${name} of table ${table}`,
	v.object({
		table: v.string(),
		name: v.string(),
		fromVersion: v.optional(v.nullable(v.number())),
	}),
	async ({ table, name, fromVersion }): Promise<ApiResult<unknown>> =>
		post(`/v1/table/${enc(table)}/branches/create`, { name, from_version: fromVersion ?? null }),
);

/** #74 delete a branch (writer-gated). */
export const deleteTableBranch = command(
	({ table, name }) => `Delete branch ${name} of table ${table}`,
	v.object({ table: v.string(), name: v.string() }),
	async ({ table, name }): Promise<ApiResult<unknown>> =>
		post(`/v1/table/${enc(table)}/branches/delete`, { name }),
);

const DeletedBranchesSchema = mirrors<components['schemas']['ListDeletedTableBranchesResponse']>()(
	v.object({
		branches: v.array(
			v.object({
				name: v.string(),
				parent_branch: v.nullable(v.string()),
				parent_version: v.number(),
				deleted_at: v.string(),
				expires_at: v.string(),
			}),
		),
	}),
);
export type DeletedBranch = v.InferOutput<typeof DeletedBranchesSchema>['branches'][number];

/** The table's deleted branches the catalog still keeps (ADR 0229), each with when it is deleted for
 *  good; read at `can_get_metadata`. Empty where the table's warehouse keeps no drops. */
export const fetchDeletedBranches = query(
	v.string(),
	async (table): Promise<ApiResult<DeletedBranch[]>> => {
		const answer = parsed(
			await post(`/management/v1/table/${enc(table)}/branches/deleted/list`, {}),
			DeletedBranchesSchema,
		);
		return answer.ok ? { ok: true, data: answer.data.branches } : answer;
	},
);

/** Bring a deleted branch back with every commit made on it (owner-gated, `can_drop`). */
export const restoreTableBranch = command(
	({ table, name }) => `Restore branch ${name} of table ${table}`,
	v.object({ table: v.string(), name: v.string() }),
	async ({ table, name }): Promise<ApiResult<unknown>> =>
		post(`/management/v1/table/${enc(table)}/branches/restore`, { name }),
);

/** #64 restore the table to a prior version. Restore mints a FRESH version pointing at the restored
 *  data (history is never rewritten); owner-gated (can_restore). */
export const restoreTableVersion = command(
	({ table, version }) => `Restore table ${table} to version ${version}`,
	v.object({ table: v.string(), version: v.number() }),
	async ({ table, version }): Promise<ApiResult<unknown>> =>
		post(`/v1/table/${enc(table)}/restore`, { version }),
);

// ── schema evolution ───────────────────────────────────────────────────────────────────────────

/** #74 add a SQL-expression column. Writer-gated (can_write_data). */
export const addColumn = command(
	({ table, name }) => `Add column ${name} to table ${table}`,
	v.object({ table: v.string(), name: v.string(), expression: v.string() }),
	async ({ table, name, expression }): Promise<ApiResult<unknown>> =>
		post(`/v1/table/${enc(table)}/add_columns`, { new_columns: [{ name, expression }] }),
);

/** #74 rename an existing column (alter_columns path→rename). Writer-gated. */
export const renameColumn = command(
	({ table, path, rename }) => `Rename column ${path} of table ${table} to ${rename}`,
	v.object({ table: v.string(), path: v.string(), rename: v.string() }),
	async ({ table, path, rename }): Promise<ApiResult<unknown>> =>
		post(`/v1/table/${enc(table)}/alter_columns`, { alterations: [{ path, rename }] }),
);

/** #74 drop a column. Writer-gated. */
export const dropColumn = command(
	({ table, name }) => `Drop column ${name} of table ${table}`,
	v.object({ table: v.string(), name: v.string() }),
	async ({ table, name }): Promise<ApiResult<unknown>> =>
		post(`/v1/table/${enc(table)}/drop_columns`, { columns: [name] }),
);

/** #74 tail — re-type an existing column (alter_columns path→data_type). A cast Lance can't perform
 *  (e.g. string→int on non-numeric text) 400s at the catalog, surfaced. Writer-gated. */
export const retypeColumn = command(
	({ table, path, type }) => `Change column ${path} of table ${table} to ${type}`,
	v.object({ table: v.string(), path: v.string(), type: v.string() }),
	async ({ table, path, type }): Promise<ApiResult<unknown>> =>
		post(`/v1/table/${enc(table)}/alter_columns`, {
			alterations: [{ path, data_type: { type } }],
		}),
);

/** #74 tail — merge or replace one field's metadata (update_field_metadata). A `null` value deletes
 *  that key. Writer-gated (can_write_data). */
export const setFieldMetadata = command(
	({ table, path }) => `Set the metadata of column ${path} in table ${table}`,
	v.object({
		table: v.string(),
		path: v.string(),
		metadata: v.record(v.string(), v.nullable(v.string())),
		replace: v.optional(v.boolean()),
	}),
	async ({ table, path, metadata, replace }): Promise<ApiResult<unknown>> =>
		post(`/v1/table/${enc(table)}/update_field_metadata`, {
			updates: [{ path, metadata, replace: replace ?? false }],
		}),
);

/** #78 — UPSERT the table's schema-level metadata. `schema_metadata/update` MERGES (the spec's
 *  "Replace" wording does not match any backend), so an omitted key is left untouched and a `null`
 *  value is what DELETES one — the table-level twin of `setFieldMetadata`'s dialect. Send only the
 *  keys you mean to change: every call bumps a Lance version. Writer-gated (can_write_data). */
export const setTableProperties = command(
	({ table }) => `Set the properties of table ${table}`,
	v.object({ table: v.string(), metadata: v.record(v.string(), v.nullable(v.string())) }),
	async ({ table, metadata }): Promise<ApiResult<unknown>> =>
		post(`/v1/table/${enc(table)}/schema_metadata/update`, { metadata }),
);

// There is deliberately NO `backfillColumn` here. `alter_table_backfill_columns` is a
// `NotImplementedError` stub in the native `dir` backend the chart pins, so the command could only
// ever return 501; the schema table now STATES that (`table-detail/
// unavailable.ts`) and points at `updateRows` below, which writes a SQL expression into an existing
// column under an optional predicate — a bounded backfill, on a door that is backed.

// ── indexes ────────────────────────────────────────────────────────────────────────────────────

/** #73 drop a named index — writer-gated (can_write_data). */
export const dropTableIndex = command(
	({ table, name }) => `Drop index ${name} of table ${table}`,
	v.object({ table: v.string(), name: v.string() }),
	async ({ table, name }): Promise<ApiResult<unknown>> =>
		catalogJSON(`/v1/table/${enc(table)}/index/${enc(name)}/drop`, { method: 'POST' }),
);

// ── the table lifecycle (#85) ──────────────────────────────────────────────────────────────────

/** #85 drop the table (deletes data + revokes its grants). Owner-gated by the catalog (can_drop).
 *  The registry list is refreshed in the SAME flight — the id it listed no longer names a table. */
export const dropTable = command(
	({ table }) => `Drop table ${table}`,
	TableArg,
	async ({ table }): Promise<ApiResult<TableLifecycleResult>> => {
		const result = parsed(
			await catalogJSON(`/v1/table/${enc(table)}/drop`, { method: 'POST' }),
			TableLifecycleResponseSchema,
		);
		if (result.ok) tablesChanged(table);
		return result;
	},
);

/** #85 deregister the table (detach from the catalog, data stays on storage). Owner-gated
 *  (can_deregister). */
export const deregisterTable = command(
	({ table }) => `Deregister table ${table}`,
	TableArg,
	async ({ table }): Promise<ApiResult<TableLifecycleResult>> => {
		const result = parsed(
			await catalogJSON(`/v1/table/${enc(table)}/deregister`, { method: 'POST' }),
			DeregisterTableResponseSchema,
		);
		if (result.ok) tablesChanged(table);
		return result;
	},
);

/** #85 rename the table within its namespace (POSTs {new_table_name}; the catalog's in-process #5b
 *  rename relocates the data + migrates FGA ownership). Gated can_drop on the source AND
 *  can_create_table on the destination parent. */
export const renameTable = command(
	({ table, newName }) => `Rename table ${table} to ${newName}`,
	v.object({ table: v.string(), newName: v.string() }),
	async ({ table, newName }): Promise<ApiResult<TableLifecycleResult>> => {
		const result = parsed(
			await post(`/v1/table/${enc(table)}/rename`, { new_table_name: newName }),
			RenameTableResponseSchema,
		);
		if (result.ok) tablesChanged(table);
		return result;
	},
);

/** #85 declare an empty table `<namespace>$<name>` — the browser-shaped create (JSON body, no Arrow);
 *  the catalog reserves the id, seeds the caller's ownership, and emits the DECLARE_TABLE marker.
 *  `location` optional (empty → the catalog picks). Gated can_create_table on the parent namespace. */
export const declareTable = command(
	({ namespace, name }) => `Declare table ${namespace}$${name}`,
	v.object({ namespace: v.string(), name: v.string(), location: v.optional(v.string()) }),
	async ({ namespace, name, location }): Promise<ApiResult<DeclareTableResult>> => {
		const result = parsed(
			await post(
				`/v1/table/${enc(childId(namespace, name))}/declare`,
				location ? { location } : {},
			),
			DeclareTableResponseSchema,
		);
		if (result.ok) tablesChanged(childId(namespace, name));
		return result;
	},
);

/** #85 update rows matching a SQL predicate. `updates` is the wire's [[column, expression], …] SET
 *  list (required); `predicate` optional (absent → all rows). Writer-gated (can_write_data).
 *  Returns the affected-row count + new version. */
export const updateRows = command(
	({ table }) => `Update rows of table ${table}`,
	v.object({
		table: v.string(),
		predicate: v.nullable(v.string()),
		updates: v.array(v.tuple([v.string(), v.string()])),
	}),
	async ({ table, predicate, updates }): Promise<ApiResult<UpdateRowsResult>> => {
		const body: { predicate?: string; updates: [string, string][] } = { updates };
		if (predicate) body.predicate = predicate;
		return parsed(await post(`/v1/table/${enc(table)}/update`, body), UpdateRowsResponseSchema);
	},
);

/** #85 delete rows matching a SQL predicate (required on the wire — there is no "delete all"
 *  default). Writer-gated (can_write_data). The response carries only the new version — the wire has
 *  no deleted-row count. */
export const deleteRows = command(
	({ table }) => `Delete rows of table ${table}`,
	v.object({ table: v.string(), predicate: v.string() }),
	async ({ table, predicate }): Promise<ApiResult<DeleteRowsResult>> =>
		parsed(await post(`/v1/table/${enc(table)}/delete`, { predicate }), DeleteRowsResponseSchema),
);

const FoundTablesSchema = mirrors<components['schemas']['TableSearchListing']>()(
	v.object({
		tables: v.array(v.object({ name: v.string(), uuid: v.string() })),
		page_token: v.optional(v.nullable(v.string())),
	}),
);
export type FoundTable = v.InferOutput<typeof FoundTablesSchema>['tables'][number];

/** The tables the reader may see whose name holds `q` (or whose uuid it spells), the first page of
 *  the catalog's table search (`GET /management/v1/tables?q=`), at most 20, in the order of the names. */
export const searchTables = query(
	v.pipe(v.string(), v.minLength(1), v.maxLength(255)),
	async (q): Promise<ApiResult<FoundTable[]>> => {
		const result = parsed(
			await catalogJSON(`/management/v1/tables?q=${enc(q)}&limit=20`),
			FoundTablesSchema,
		);
		return result.ok ? { ok: true, data: result.data.tables } : result;
	},
);
