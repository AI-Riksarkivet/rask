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
	type TablePolicy,
	type TableHistory,
	type TableLifecycleResult,
	type UpdateRowsResult,
} from '../catalog';

import { catalogJSON, catalogListing, parsed } from '#lib/doors.ts';
import { childId, DELIMITER, parentNamespaceOrNull, warehouseOf } from '#lib/api/identifiers.ts';
import { namespaceTables } from '#lib/remote/warehouses.api.ts';
import {
	PolicyDescribeSchema,
	PolicyResponseSchema,
	PolicySetSchema,
	type Policy,
} from '#lib/policies.ts';
import { ContractResponseSchema, type ContractResponse } from '../contract';
import { LINEAGE_MAX_DEPTH, TableLineageSchema, type TableLineage } from '../lineage';
import { VersionProvenanceSchema, type VersionProvenance } from '../provenance';

// The catalog's table doors that carry JSON. A write that changes which tables exist refreshes the table lists
// (`tablesChanged`). No other write refreshes `fetchTableDetail`, so its caller must.

const enc = encodeURIComponent;

/** Gives an answer its generated type without checking it. */
function typedAs<T>(result: ApiResult<unknown>): ApiResult<T> {
	return result.ok ? { ok: true, data: result.data as T } : result;
}

const post = (path: string, body: unknown): Promise<ApiResult<unknown>> =>
	catalogJSON(path, { method: 'POST', body: JSON.stringify(body ?? {}) });

const TableArg = v.object({ table: v.string() });

const GcBoundsSchema = v.object({
	retention_days: v.optional(v.nullable(v.number())),
	retain_versions: v.optional(v.nullable(v.number())),
});

const FoundTablesSchema = mirrors<components['schemas']['TableSearchListing']>()(
	v.object({
		tables: v.array(
			v.object({
				name: v.string(),
				uuid: v.string(),
				/** By its own protection, not by that of its namespace or warehouse. */
				protected: v.boolean(),
			}),
		),
		page_token: v.optional(v.nullable(v.string())),
	}),
);
export type FoundTable = v.InferOutput<typeof FoundTablesSchema>['tables'][number];
/** `more` is true when the reading stopped before the end; what is left may hold nothing the reader can see. */
export type FoundTables = { tables: FoundTable[]; more: boolean };

/** The longest text the catalog's table search takes. */
const LONGEST_SEARCH = 255;

const WantedTables = v.object({
	warehouse: v.optional(v.string()),
	/** Only the tables in this namespace and in those beneath it. */
	namespace: v.optional(v.string()),
	label: v.optional(v.string()),
	/** Text the table's full name holds, in any case, or the table's uuid. */
	q: v.optional(
		v.pipe(
			v.string(),
			v.transform((text) => text.slice(0, LONGEST_SEARCH)),
		),
	),
	/** Stop once this many are found; left out, every table is read. */
	enough: v.optional(v.number()),
});

/** The tables the reader may see, by name: of a warehouse, of a namespace, or of every warehouse. A reader of every
 *  warehouse gives `enough`, because their number has no bound. */
export const fetchTables = query(WantedTables, async (wanted): Promise<ApiResult<FoundTables>> => {
	const { enough, ...filters } = wanted;
	const params = new URLSearchParams();
	for (const [name, value] of Object.entries(filters))
		if (value !== undefined) params.set(name, value);
	if (enough !== undefined) params.set('limit', String(enough));
	const result = parsed(
		await catalogListing(`/management/v1/tables?${params.toString()}`, 'tables', { enough }),
		FoundTablesSchema,
	);
	if (!result.ok) return result;
	const { tables, page_token: next } = result.data;
	const kept = tables.slice(0, enough);
	return { ok: true, data: { tables: kept, more: Boolean(next) || kept.length < tables.length } };
});

/** Reads again each list of tables on which something at or beneath `id` can stand. A search by text is left out: it is
 *  read again whenever it is asked for. */
export function tableListsChanged(id: string): void {
	const holds = (place: string, name: string): boolean =>
		place === name || name.startsWith(`${place}${DELIMITER}`);
	fetchTables.refreshEveryRead(
		({ warehouse, namespace, q }) =>
			q === undefined &&
			(warehouse === undefined || warehouse === warehouseOf(id)) &&
			(namespace === undefined || holds(namespace, id) || holds(id, namespace)),
	);
}

/** Reads the table lists again; call it after any write that adds, removes or renames `table`. */
export function tablesChanged(table: string): void {
	tableListsChanged(table);
	const namespace = parentNamespaceOrNull(table);
	if (namespace !== null) namespaceTables.refreshIfRead(namespace);
}

/** One dropped table or namespace in the trash. `expired` is the catalog's own judgement of the deadline: its
 *  undrop refuses such an entry. */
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

/** The dropped tables that held this name and are still in the trash. */
export const fetchTableTasks = query(v.string(), async (table): Promise<ApiResult<TrashEntry[]>> =>
	parsed(
		await catalogJSON(`/management/v1/table/${enc(table)}/tasks`),
		v.pipe(
			v.object({ trash: v.array(TrashEntrySchema) }),
			v.transform((tasks) => tasks.trash),
		),
	),
);

export const LOG_PAGE_SIZE = 50;

/** One page of the table's commit log, newest first. An answer that fails its schema rejects the read. */
export const fetchTableLog = query(
	v.object({ table: v.string(), pageToken: v.optional(v.string()) }),
	async ({ table, pageToken }): Promise<ApiResult<TableHistory>> =>
		fetchTableHistory(table, LOG_PAGE_SIZE, pageToken),
);

/** The table's data contract; `contract` is null for a table that has none. */
export const fetchTableContract = query(
	v.string(),
	async (table): Promise<ApiResult<ContractResponse>> =>
		parsed(
			await catalogJSON(`/management/v1/table/${enc(table)}/contract/describe`, { method: 'POST' }),
			ContractResponseSchema,
		),
);

/** What the table was written from (`upstream`) or what was written from it (`downstream`), within `depth` links.
 *  The catalog leaves out what the reader may not see. */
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

/** The commit behind `version` of the table on `branch` (leave it out for main). Test a failure with
 *  `noRecordedCommit`: the catalog answers 404 when it recorded no commit for the version. */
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

/** Recovers a dropped table from the trash. After the recovery window the catalog answers 409, and once the table has left
 * the trash 404, or 403 where the caller sees nothing above it. */
export const undropTable = command(
	({ table }) => `Undrop table ${table}`,
	// Give the `uuid` where several dropped tables held the name: without it the catalog answers 409.
	v.object({ table: v.string(), uuid: v.optional(v.string()) }),
	async ({ table, uuid }): Promise<ApiResult<unknown>> => {
		const query = uuid === undefined ? '' : `?uuid=${enc(uuid)}`;
		const res = await catalogJSON(`/management/v1/table/${enc(table)}/undrop${query}`, {
			method: 'POST',
		});
		if (res.ok) {
			tablesChanged(table);
			// The page that offers the undrop holds this table's 404 in the cache.
			void fetchTableDetail({ table }).refresh();
		}
		return res;
	},
);

/** Everything the table's page shows. A failed describe is the answer's own failure. Any other part is `null`
 *  where the table has none (a 404) and `{ error: status }` where the read failed;
 *  a policy's 404 is a failure, since the describe has just answered. */
export const fetchTableDetail = query(
	TableArg,
	async ({ table }): Promise<ApiResult<TableDetail>> => {
		const base = `${CATALOG_API}/v1/table/${enc(table)}`;
		const management = `${CATALOG_API}/management/v1/table/${enc(table)}`;
		const read = (path: string, at: string = base) =>
			authorizedFetch(`${at}/${path}`, { method: 'POST' });
		const part = async (res: Response): Promise<unknown> => {
			if (res.ok) return res.json();
			return res.status === 404 ? null : { error: res.status };
		};
		const listing = async (path: string, key: string): Promise<unknown> => {
			const answer = await catalogListing(`/v1/table/${enc(table)}/${path}`, key, {
				init: { method: 'POST' },
			});
			if (answer.ok) return answer.data;
			return answer.status === 404 ? null : { error: answer.status };
		};
		const policyPart = async (res: Response): Promise<TablePolicy | PartError> => {
			if (!res.ok) return { error: res.status };
			const answer = v.safeParse(PolicyDescribeSchema, await res.json());
			if (!answer.success) return { error: 502 };
			const { effective, ...described } = answer.output;
			return { own: described.set ? described : null, effective: effective ?? null };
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
			const described = parse(TableDescribeSchema, await describe.json());
			// A table that is only declared has no dataset, so every read below would answer 404.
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
					// The version the catalog creates every table at (`data_storage_version` in its
					// `services/tables/creation.py`).
					format: { name: 'Lance', storage_version: '2.2' },
				} as TableDetail,
			};
		} catch (err) {
			return { ok: false, status: 502, detail: String(err) };
		}
	},
);

/** The versions a clean-up with these bounds would delete, and the tags that protect others. Deletes nothing.
 *  Needs `can_drop`. */
export const previewMaintenance = query(
	v.object({ table: v.string(), bounds: GcBoundsSchema }),
	async ({ table, bounds }: { table: string; bounds: GcBounds }): Promise<ApiResult<GcPreview>> =>
		typedAs<GcPreview>(
			await post(`/management/v1/table/${enc(table)}/maintenance/preview`, bounds),
		),
);

/** Changes the fields `policy` carries and keeps the others. Needs `can_drop`. */
export const setTablePolicy = command(
	({ table }) => `Set the maintenance policy of table ${table}`,
	v.object({ table: v.string(), policy: PolicySetSchema }),
	async ({ table, policy }): Promise<ApiResult<Policy>> =>
		parsed(
			await post(`/management/v1/table/${enc(table)}/policy/set`, policy),
			PolicyResponseSchema,
		),
);

/** Succeeds where no policy is set too. Needs `can_drop`. */
export const deleteTablePolicy = command(
	({ table }) => `Remove the maintenance policy of table ${table}`,
	TableArg,
	async ({ table }): Promise<ApiResult<{ status: string }>> =>
		typedAs<{ status: string }>(
			await catalogJSON(`/management/v1/table/${enc(table)}/policy/delete`, { method: 'POST' }),
		),
);

/** Deletes old versions for good, except those a tag names. Needs `can_drop`. */
export const runMaintenance = command(
	({ table }) => `Reclaim old versions of table ${table}`,
	v.object({ table: v.string(), bounds: GcBoundsSchema }),
	async ({ table, bounds }: { table: string; bounds: GcBounds }): Promise<ApiResult<GcRunResult>> =>
		typedAs<GcRunResult>(await post(`/management/v1/table/${enc(table)}/maintenance/run`, bounds)),
);

/** Needs `can_create_tag`. */
export const createTableTag = command(
	({ table, tag, version }) => `Tag version ${version} of table ${table} as ${tag}`,
	v.object({ table: v.string(), tag: v.string(), version: v.number() }),
	async ({ table, tag, version }): Promise<ApiResult<unknown>> =>
		post(`/v1/table/${enc(table)}/tags/create`, { tag, version }),
);

export const deleteTableTag = command(
	({ table, tag }) => `Delete tag ${tag} of table ${table}`,
	v.object({ table: v.string(), tag: v.string() }),
	async ({ table, tag }): Promise<ApiResult<unknown>> =>
		post(`/v1/table/${enc(table)}/tags/delete`, { tag }),
);

/** Needs `can_update_tag`. */
export const moveTableTag = command(
	({ table, tag, version }) => `Move tag ${tag} of table ${table} to version ${version}`,
	v.object({ table: v.string(), tag: v.string(), version: v.number() }),
	async ({ table, tag, version }): Promise<ApiResult<unknown>> =>
		post(`/v1/table/${enc(table)}/tags/update`, { tag, version }),
);

/** Branches from `fromVersion`, or from the latest version without it. Needs `can_create_branch`. */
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

/** The deleted branches that can still be restored, each with its deadline. Empty where the table's warehouse
 *  keeps no drops. */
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

/** Brings a deleted branch back with every commit made on it. Needs `can_drop`. */
export const restoreTableBranch = command(
	({ table, name }) => `Restore branch ${name} of table ${table}`,
	v.object({ table: v.string(), name: v.string() }),
	async ({ table, name }): Promise<ApiResult<unknown>> =>
		post(`/management/v1/table/${enc(table)}/branches/restore`, { name }),
);

/** Makes a new version with the content of `version`; the versions between stay in the log. Needs `can_restore`. */
export const restoreTableVersion = command(
	({ table, version }) => `Restore table ${table} to version ${version}`,
	v.object({ table: v.string(), version: v.number() }),
	async ({ table, version }): Promise<ApiResult<unknown>> =>
		post(`/v1/table/${enc(table)}/restore`, { version }),
);

/** Adds a column whose values are the SQL `expression`. Needs `can_write_data`, as every column write does. */
export const addColumn = command(
	({ table, name }) => `Add column ${name} to table ${table}`,
	v.object({ table: v.string(), name: v.string(), expression: v.string() }),
	async ({ table, name, expression }): Promise<ApiResult<unknown>> =>
		post(`/v1/table/${enc(table)}/add_columns`, { new_columns: [{ name, expression }] }),
);

export const renameColumn = command(
	({ table, path, rename }) => `Rename column ${path} of table ${table} to ${rename}`,
	v.object({ table: v.string(), path: v.string(), rename: v.string() }),
	async ({ table, path, rename }): Promise<ApiResult<unknown>> =>
		post(`/v1/table/${enc(table)}/alter_columns`, { alterations: [{ path, rename }] }),
);

export const dropColumn = command(
	({ table, name }) => `Drop column ${name} of table ${table}`,
	v.object({ table: v.string(), name: v.string() }),
	async ({ table, name }): Promise<ApiResult<unknown>> =>
		post(`/v1/table/${enc(table)}/drop_columns`, { columns: [name] }),
);

/** The catalog answers 400 for a cast Lance cannot do. */
export const retypeColumn = command(
	({ table, path, type }) => `Change column ${path} of table ${table} to ${type}`,
	v.object({ table: v.string(), path: v.string(), type: v.string() }),
	async ({ table, path, type }): Promise<ApiResult<unknown>> =>
		post(`/v1/table/${enc(table)}/alter_columns`, {
			alterations: [{ path, data_type: { type } }],
		}),
);

/** Merges `metadata` into the column's, or takes its place with `replace`. A `null` value deletes the key. */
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

/** Merges `metadata` into the table's own, whatever the spec's word "Replace" says: a key left out stays, and a
 *  `null` value deletes one. Every call makes a new version of the table. */
export const setTableProperties = command(
	({ table }) => `Set the properties of table ${table}`,
	v.object({ table: v.string(), metadata: v.record(v.string(), v.nullable(v.string())) }),
	async ({ table, metadata }): Promise<ApiResult<unknown>> =>
		post(`/v1/table/${enc(table)}/schema_metadata/update`, { metadata }),
);

/** Needs `can_write_data`. */
export const dropTableIndex = command(
	({ table, name }) => `Drop index ${name} of table ${table}`,
	v.object({ table: v.string(), name: v.string() }),
	async ({ table, name }): Promise<ApiResult<unknown>> =>
		catalogJSON(`/v1/table/${enc(table)}/index/${enc(name)}/drop`, { method: 'POST' }),
);

/** Whether the table can be recovered is its warehouse's delete profile (`deleteProfileOf`). Needs `can_drop`. */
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

/** Removes the table from the catalog and leaves its data in storage. Needs `can_deregister`. */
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

/** Renames the table within its namespace. Needs `can_drop` on it and `can_create_table` on the namespace. */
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

/** Reserves the id for a table with no data and no schema; `createTableWithRows` writes its first rows. Without
 *  a `location` the catalog picks one. Needs `can_create_table` on the namespace. */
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

/** Sets each `[column, SQL expression]` of `updates` on the rows matching `predicate`; `null` or an empty one
 *  changes every row. Needs `can_write_data`. */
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

/** Deletes the rows matching a SQL predicate. The answer has no row count. Needs `can_write_data`. */
export const deleteRows = command(
	({ table }) => `Delete rows of table ${table}`,
	v.object({ table: v.string(), predicate: v.string() }),
	async ({ table, predicate }): Promise<ApiResult<DeleteRowsResult>> =>
		parsed(await post(`/v1/table/${enc(table)}/delete`, { predicate }), DeleteRowsResponseSchema),
);
