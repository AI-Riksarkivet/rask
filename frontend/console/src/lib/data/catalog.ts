// Typed client for the CATALOG service at `/api/catalog` (the person's bearer attached).
// Types are generated from docs/catalog-openapi.json (`bun run gen:types:catalog`) — never hand-mirrored.
// The describe route serializes with response_model_exclude_none, so its null fields arrive absent —
// read optional fields with `?? null` rather than trusting the generated required-nullable shape.
//
// The table-LIFECYCLE transport (registry list, detail aggregate, policy, GC, tags,
// branches, restore, schema evolution, indexes, drop/deregister/rename/declare, row update/delete)
// lives in `remote/catalog.api.ts`. What stays here: the wire CONTRACTS (types + the valibot schemas
// that module parses with) and the byte clients — the Arrow preview/insert — and the commit log.
import { parse } from '#lib/api/index.ts';
import * as v from 'valibot';
import type { components } from '#lib/api/generated/catalog.ts';
import { mirrors } from '#lib/api/mirrors.ts';
import {
	type ApiResult,
	requestBinary as requestBin,
	requestBytes as requestBytesRaw,
	requestJSON as request,
} from '#lib/http.ts';
import type { Policy } from '#lib/policies.ts';
import { command } from '#lib/reads.svelte.ts';
import { parentNamespaceOrNull } from '#lib/api/identifiers.ts';
import { namespaceTables } from '#lib/remote/warehouses.api.ts';
import { CATALOG_API } from '#lib/upstreams.ts';

/** The describe fields the table page reads (`DescribeTableResponse`), parsed at the boundary: a body
 *  that drifts from them is the data layer's 502, never a cast. Loose, so the rest of the answer rides
 *  along untouched. `schema` is the console's own: its fields are carried unparsed to the schema view. */
const stringMap = v.optional(v.nullable(v.record(v.string(), v.string())));
export const TableDescribeSchema = mirrors<
	components['schemas']['DescribeTableResponse'],
	'schema'
>()(
	v.looseObject({
		version: v.optional(v.nullable(v.number())),
		location: v.optional(v.nullable(v.string())),
		is_only_declared: v.optional(v.nullable(v.boolean())),
		properties: stringMap,
		metadata: stringMap,
		schema: v.optional(v.nullable(v.looseObject({ fields: v.optional(v.array(v.unknown())) }))),
	}),
);
export type TableDescribe = v.InferOutput<typeof TableDescribeSchema>;
export type TableStats = components['schemas']['GetTableStatsResponse'];
export type TableTags = components['schemas']['ListTableTagsResponse'];
export type TableBranches = components['schemas']['ListTableBranchesResponse'];
export type TableIndexes = components['schemas']['ListTableIndicesResponse'];
export type Warehouse = components['schemas']['WarehouseResponse'];
export type CreateWarehouse = components['schemas']['CreateWarehouseRequest'];

/** A part the detail read could not resolve: `null` means genuinely absent (a part's 404, or a policy
 * describe's `set: false`), `{ error }` means a failure (5xx/403, or a policy read's 404 or contract
 * drift) — the page renders "unavailable" for the latter, never an affirmative "none" that would
 * invite an overwriting write. */
export type PartError = { error: number };
export function partErrored<T>(part: T | PartError | null): part is PartError {
	return part !== null && typeof part === 'object' && 'error' in part;
}

/** The detail-page aggregate `fetchTableDetail` assembles from five POST-shaped catalog reads —
 * `describe` gates the whole page (its failure is the page status), the rest are per-part optional. */
export type TableDetail = {
	describe: TableDescribe;
	stats: TableStats | PartError | null;
	tags: TableTags | PartError | null;
	branches: TableBranches | PartError | null;
	indexes: TableIndexes | PartError | null;
	policy: Policy | PartError | null;
	format?: { name: string; storage_version: string }; // #78 the catalog's fixed Lance file format
	/** The table is declared and holds no version yet (`is_only_declared`): no part was read. */
	declared?: boolean;
};

/** The catalog's name for the shared status-aware `ApiResult` (`#lib/api/client.ts`). */
export type CatalogResult<T> = ApiResult<T>;

const requestJSON = (path: string, init?: RequestInit) => request(CATALOG_API, path, init);
const requestBytes = (path: string, body: BodyInit, idempotencyKey: string) =>
	requestBytesRaw(CATALOG_API, path, body, { idempotencyKey });

const enc = encodeURIComponent;

// The TABLE-scoped access surfaces (#72 grant/revoke, #81 graph) live with the namespace ones in
// `remote/access-objects.api.ts`, kind-generalized over 'table' | 'namespace'. Their contracts live in
// `./namespace`.

export type TablesList = components['schemas']['ListTablesResponse'];

// The registry list (#52, `<ns>$<table>` names) and the detail aggregate live in `remote/catalog.api.ts`.

/** The preview's row bound: a preview is a glance, never an export. */
const MAX_PREVIEW_ROWS = 500;

/** Preview: the first `limit` rows (1..{@link MAX_PREVIEW_ROWS}) as an Arrow-IPC FILE (the catalog's
 * query wire format), a spec `QueryTable` with no vector. Reader-gated (can_read_data) at the catalog.
 * The caller parses the bytes with apache-arrow. */
export const queryTableRows = (table: string, limit: number) =>
	requestBin(CATALOG_API, `v1/table/${enc(table)}/query`, {
		method: 'POST',
		headers: { 'content-type': 'application/json' },
		body: JSON.stringify({
			k: Math.min(Math.max(Math.floor(limit) || 1, 1), MAX_PREVIEW_ROWS),
			vector: {},
		}),
	});

// Policy set/delete (#50), the GC preview/run pair (#75) and the version REFS —
// tags, branches, restore (#64/#74) — live in `remote/catalog.api.ts`. Their
// bodies are unchanged; these types are what both sides read them as.
export type GcBounds = { retention_days?: number | null; retain_versions?: number | null };
export type GcPreview = components['schemas']['GcPreview'];
export type GcRunResult = components['schemas']['GcRunResult'];

// #113 the commit log — `GET /management/v1/table/{id}/history?limit=N&page_token=…`, read out of the FORMAT
// (Lance's transaction log joined to `versions()`), a page at a time, newest first. The row shape is
// field-driven, not fixed: `version` / `timestamp` / `operation` always, then whichever of the transaction's
// own detail fields that operation carries (`tables.versions._TXN_DETAIL_FIELDS`), list-valued ones collapsed
// to a count. Measured against the real dir backend: an `Overwrite` has NO `predicate` key at all (absent, not
// null), so this is a LOOSE object and the renderer works off the keys present — a per-operation switch would
// mislabel the operations Lance adds next. The row is open in the generated model too
// (`additionalProperties: true`), hence a hand-written schema.
const HistoryRowSchema = v.looseObject({
	version: v.number(),
	// The commit time as the catalog serves it: an aware ISO time (`lancekit.versions.committed_at`, UTC). A
	// value carrying no offset is shown verbatim and never handed to `new Date()`, which would read it as the
	// browser's local time (`committedAt` in `history.ts`).
	timestamp: v.optional(v.nullable(v.string())),
	// Lance's own vocabulary (`Overwrite`/`Append`/`Delete`/`Update`/`Merge`/`Rewrite`/`CreateIndex`/
	// `Restore`), NOT the catalog's (`create_table`/`insert`). `null` when the transaction file was
	// unreadable — the version still belongs in the log.
	operation: v.optional(v.nullable(v.string())),
	schema_set: v.optional(v.nullable(v.boolean())),
	// The commit the catalog recorded behind the version (ADR 0231): who committed it, and the run and job
	// its writer named; each absent where none is recorded.
	author: v.optional(v.nullable(v.string())),
	job: v.optional(v.nullable(v.string())),
	job_namespace: v.optional(v.nullable(v.string())),
	run_id: v.optional(v.nullable(v.string())),
});
const TableHistorySchema = v.looseObject({
	table: v.optional(v.string()),
	versions: v.array(HistoryRowSchema),
	/** Continues the log below the last version this page served; absent once the oldest is served. */
	page_token: v.optional(v.nullable(v.string())),
});
export type HistoryRow = v.InferOutput<typeof HistoryRowSchema>;
export type TableHistory = v.InferOutput<typeof TableHistorySchema>;

/** #113 one page of the table's commit log, newest first, continuing below `pageToken` when given.
 * Reader-gated at the catalog (`can_get_metadata`). `limit` (at most 200 at the door) bounds the
 * transaction reads, so it is a real page size, not a client-side slice. */
export const fetchTableHistory = async (
	table: string,
	limit: number,
	pageToken?: string,
): Promise<ApiResult<TableHistory>> => {
	const after = pageToken === undefined ? '' : `&page_token=${enc(pageToken)}`;
	const res = await requestJSON(`management/v1/table/${enc(table)}/history?limit=${limit}${after}`);
	return res.ok ? { ok: true, data: parse(TableHistorySchema, res.data) } : res;
};

/** A write of Arrow-IPC rows (built in the browser via apache-arrow) into one table. The bytes are
 *  not a schema-validated value, so the two row writes are declared `unchecked`. `key` is the write's
 *  Idempotency-Key, which a retry of the same rows sends again (`WriteKey`). */
interface RowsWrite {
	table: string;
	arrow: Uint8Array;
	key: string;
}

/** The FIRST write of a table — create it FROM Arrow-IPC rows (built in the browser via apache-arrow).
 *
 * This is the door {@link insertRows} cannot be. An insert opens the table's dataset to coerce the
 * batch to its schema, so it 404s for a table that has no dataset yet — which is every table that
 * was only DECLARED (`declareTable` reserves the id and writes no bytes). The catalog's create path
 * lands the first data version into a declared-only table's already-reserved location, so the same
 * call both creates a brand-new table and fills a declared one; no `mode` is sent, because neither
 * case is an overwrite of anything.
 *
 * Gated `can_create_table` on the parent namespace at the catalog.
 */
export const createTableWithRows = command(
	({ table }: RowsWrite) => `Create table ${table} with rows`,
	'unchecked',
	async ({ table, arrow, key }: RowsWrite) => {
		const result = await requestBytes(`v1/table/${enc(table)}/create`, arrow as BodyInit, key);
		// The spec's ListTables on its namespace lists it now, which the sidebar's tree reads.
		const namespace = parentNamespaceOrNull(table);
		if (result.ok && namespace !== null) namespaceTables.refreshIfRead(namespace);
		return result;
	},
);

/** #64 data-plane row insert — append Arrow-IPC rows (built in the browser via apache-arrow). Writer-gated
 * (can_write_data) at the catalog. `mode=append` never rewrites existing versions.
 * Requires a table that already HOLDS data — see {@link createTableWithRows} for the first write. */
export const insertRows = command(
	({ table }: RowsWrite) => `Insert rows into table ${table}`,
	'unchecked',
	async ({ table, arrow, key }: RowsWrite) =>
		requestBytes(`v1/table/${enc(table)}/insert?mode=append`, arrow as BodyInit, key),
);

// Schema evolution (#74: add / rename / drop / re-type a column, the field- and table-level property
// writes) and index build/drop (#73) live in `remote/catalog.api.ts`, one function per operation.

/** #74 tail — scalar re-type targets for alter_columns, each spelled as DescribeTable spells a column's type
 * (`JsonArrowDataType`). A cast Lance can't perform (e.g. utf8→int on non-numeric text) 400s at the catalog, surfaced. */
export const RETYPE_TYPES = [
	'int8',
	'int16',
	'int32',
	'int64',
	'uint8',
	'uint16',
	'uint32',
	'uint64',
	'float16',
	'float32',
	'float64',
	'utf8',
	'large_utf8',
	'bool',
	'date32',
	'date64',
	'binary',
	'large_binary',
] as const;

// The warehouse TRANSPORT (list / describe / create / activate / bind) lives in
// `remote/warehouses.api.ts`. This module keeps the table surface plus the shared wire contracts.

// The lance-namespace table-lifecycle wire contracts (#85). All-optional and nullable where the spec says
// so; the catalog serializes with response_model_exclude_none, so a null field arrives absent. Parsed (not
// cast) at the boundary per the `#lib/api` parse-don't-validate rule: a schema drift is surfaced instead of
// lying downstream. The parse runs in `remote/catalog.api.ts`, so these are exported — the contract
// stays here, beside the types it defines.
const optionalMap = v.optional(v.nullable(v.record(v.string(), v.string())));
const optionalText = v.optional(v.nullable(v.string()));

/** A drop's answer; a deregister's is the same shape. */
export const TableLifecycleResponseSchema = mirrors<components['schemas']['DropTableResponse']>()(
	v.object({
		context: optionalMap,
		transaction_id: optionalText,
		id: v.optional(v.nullable(v.array(v.string()))),
		location: optionalText,
		properties: optionalMap,
	}),
);
export const DeregisterTableResponseSchema = mirrors<
	components['schemas']['DeregisterTableResponse']
>()(TableLifecycleResponseSchema);
export type TableLifecycleResult = v.InferOutput<typeof TableLifecycleResponseSchema>;

export const RenameTableResponseSchema = mirrors<components['schemas']['RenameTableResponse']>()(
	v.object({
		context: optionalMap,
		transaction_id: optionalText,
	}),
);

export const DeclareTableResponseSchema = mirrors<components['schemas']['DeclareTableResponse']>()(
	v.object({
		context: optionalMap,
		transaction_id: optionalText,
		location: optionalText,
		storage_options: optionalMap,
		properties: optionalMap,
		managed_versioning: v.optional(v.nullable(v.boolean())),
	}),
);
export type DeclareTableResult = v.InferOutput<typeof DeclareTableResponseSchema>;

// UpdateTableResponse: updated_rows + version are REQUIRED on the wire (lance-namespace spec) — the
// affected-row count the UI surfaces. DeleteFromTableResponse carries NO row count, only the new version.
export const UpdateRowsResponseSchema = mirrors<components['schemas']['UpdateTableResponse']>()(
	v.object({
		transaction_id: optionalText,
		updated_rows: v.number(),
		version: v.number(),
	}),
);
export type UpdateRowsResult = v.InferOutput<typeof UpdateRowsResponseSchema>;

export const DeleteRowsResponseSchema = mirrors<components['schemas']['DeleteFromTableResponse']>()(
	v.object({
		transaction_id: optionalText,
		version: v.optional(v.nullable(v.number())),
	}),
);
export type DeleteRowsResult = v.InferOutput<typeof DeleteRowsResponseSchema>;

// The table lifecycle commands — drop / deregister / rename / declare, and the row update and
// delete — live in `remote/catalog.api.ts`, which parses each reply against the schemas above.
//
// The console offers no async column backfill: `alter_table_backfill_columns` is one of the six ops
// the pinned native backend stubs (501 for every table). What the UI says in its
// place is `table-detail/unavailable.ts`.

// The lance-namespace DropNamespaceResponse wire contract (every field optional and nullable — the
// catalog serializes with response_model_exclude_none). Parsed (not cast) at the boundary per the
// `#lib/api` parse-don't-validate rule: a schema drift throws to the caller instead of lying downstream.
export const DropNamespaceResponseSchema = mirrors<
	components['schemas']['DropNamespaceResponse']
>()(
	v.object({
		context: optionalMap,
		properties: optionalMap,
		transaction_id: v.optional(v.nullable(v.array(v.string()))),
	}),
);
export type DropNamespace = v.InferOutput<typeof DropNamespaceResponseSchema>;
// The drop itself is a command in `remote/namespace.api.ts`.
