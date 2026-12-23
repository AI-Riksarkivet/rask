// The table's types and response schemas, its commit log, and the calls that carry Arrow bytes. The JSON calls
// are in `remote/catalog.api.ts`.
//
// The catalog leaves a null field out of its answers, so read one with `?? null` even where the generated type
// says it is required.
import { parse } from '#lib/api/index.ts';
import * as v from 'valibot';
import { formatBytes } from '@ui-kit/core/utils';
import type { components } from '#lib/api/generated/catalog.ts';
import { mirrors } from '#lib/api/mirrors.ts';
import {
	type ApiResult,
	requestBinary as requestBin,
	requestBytes as requestBytesRaw,
	requestJSON as request,
} from '#lib/api/client.ts';
import type { EffectivePolicy, Policy } from '#lib/policies.ts';
import { command } from '#lib/reads.svelte.ts';
import { catalogPath } from '#lib/catalog-trail.ts';
import { CATALOG_API } from '#lib/upstreams.ts';
import type { PreviewChoice } from './preview-choice.ts';
import type { VersionProvenance } from './provenance.ts';

const stringMap = v.optional(v.nullable(v.record(v.string(), v.string())));
/** The fields the table page reads. The schema's fields are passed on unparsed. */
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
/** What a table's newest version takes, its files included. */
export const TableSizeSchema = mirrors<components['schemas']['TableSize']>()(
	v.object({
		bytes: v.number(),
		blob_bytes: v.number(),
		/** False where some files' sizes are not known, so that `bytes` may be too low. */
		complete: v.boolean(),
	}),
);
export type TableSize = v.InferOutput<typeof TableSizeSchema>;
/** `88.9 MiB`, or `at least 88.9 MiB`. */
export const sizeInWords = ({ bytes, complete }: TableSize): string =>
	`${complete ? '' : 'at least '}${formatBytes(bytes)}`;
export type TableTags = components['schemas']['ListTableTagsResponse'];
/** A tag's name, and the version, on a branch or on main, that it names. */
export type TableTag = [name: string, target: { version?: number; branch?: string | null }];
export type TableBranches = components['schemas']['ListTableBranchesResponse'];
export type TableIndexes = components['schemas']['ListTableIndicesResponse'];
export type Warehouse = components['schemas']['WarehouseResponse'];
export type CreateWarehouse = components['schemas']['CreateWarehouseRequest'];

/** The status of a part of the detail read that failed. `null` in its place means the table has none. The page
 * must not show a failed part as none: that invites a write over what is there. */
export type PartError = { error: number };
export function partErrored<T>(part: T | PartError | null): part is PartError {
	return part !== null && typeof part === 'object' && 'error' in part;
}

/** A table's own maintenance policy, if it has one, and what applies to it whichever policy that comes from. */
export type TablePolicy = { own: Policy | null; effective: EffectivePolicy | null };

/** What `fetchTableDetail` reads. A failed `describe` fails the whole read; any other part fails alone. */
export type TableDetail = {
	describe: TableDescribe;
	stats: TableStats | PartError | null;
	size: TableSize | PartError | null;
	tags: TableTags | PartError | null;
	branches: TableBranches | PartError | null;
	indexes: TableIndexes | PartError | null;
	/** `null` where the table is only declared, so that nothing was read. */
	policy: TablePolicy | PartError | null;
	/** `null` where the catalog recorded no write. */
	lastWrite: VersionProvenance | PartError | null;
	format?: { name: string; storage_version: string };
	/** The table is declared and holds no version yet: no part was read. */
	declared?: boolean;
};

export type CatalogResult<T> = ApiResult<T>;

const requestJSON = (path: string, init?: RequestInit) => request(CATALOG_API, path, init);
const requestBytes = (path: string, body: BodyInit, idempotencyKey: string) =>
	requestBytesRaw(CATALOG_API, path, body, { idempotencyKey });

const enc = encodeURIComponent;

const MAX_PREVIEW_ROWS = 500;

/** The first `limit` rows (1 to {@link MAX_PREVIEW_ROWS}) as an Arrow IPC file. Needs `can_read_data`. The catalog
 *  answers 406 for a branch. */
export const queryTableRows = (
	table: string,
	limit: number,
	{ version, branch, columns }: PreviewChoice = {},
) =>
	requestBin(CATALOG_API, `v1/table/${enc(table)}/query`, {
		method: 'POST',
		headers: { 'content-type': 'application/json' },
		body: JSON.stringify({
			k: Math.min(Math.max(Math.floor(limit) || 1, 1), MAX_PREVIEW_ROWS),
			vector: {},
			version,
			branch,
			columns: columns && { column_names: columns },
		}),
	});

export type GcBounds = { retention_days?: number | null; retain_versions?: number | null };
export type GcPreview = components['schemas']['GcPreview'];

/** One version of a table. Beside these fields a row carries whichever details Lance records for its operation, with a list
 *  given as its length. */
const HistoryRowSchema = v.looseObject({
	version: v.number(),
	timestamp: v.string(),
	// Lance's name for it (`Append`, `Overwrite`); absent when the transaction could not be read.
	operation: v.optional(v.nullable(v.string())),
	// The catalog's own name (`insert`, `compact_table`); absent, like the author and the run, where it recorded nothing.
	recorded_operation: v.optional(v.nullable(v.string())),
	rows: v.optional(v.nullable(v.number())),
	rows_changed: v.optional(v.nullable(v.number())),
	files: v.optional(v.nullable(v.number())),
	files_changed: v.optional(v.nullable(v.number())),
	predicate: v.optional(v.nullable(v.string())),
	schema_set: v.optional(v.nullable(v.boolean())),
	// Of a column's files written again: how many, and whether any value is another one now.
	replacements: v.optional(v.nullable(v.number())),
	data_change: v.optional(v.nullable(v.boolean())),
	author: v.optional(v.nullable(v.string())),
	job: v.optional(v.nullable(v.string())),
	job_namespace: v.optional(v.nullable(v.string())),
	run_id: v.optional(v.nullable(v.string())),
});
const TableHistorySchema = v.looseObject({
	table: v.optional(v.string()),
	versions: v.array(HistoryRowSchema),
	/** Reads the next, older page; absent on the last. */
	page_token: v.optional(v.nullable(v.string())),
});
export type HistoryRow = v.InferOutput<typeof HistoryRowSchema>;
export type TableHistory = v.InferOutput<typeof TableHistorySchema>;

/** One page of the table's commit log, newest first. `limit` is at most 200. Needs `can_get_metadata`. */
export const fetchTableHistory = async (
	table: string,
	limit: number,
	pageToken?: string,
): Promise<ApiResult<TableHistory>> => {
	const after = pageToken === undefined ? '' : `&page_token=${enc(pageToken)}`;
	const res = await requestJSON(`management/v1/table/${enc(table)}/history?limit=${limit}${after}`);
	return res.ok ? { ok: true, data: parse(TableHistorySchema, res.data) } : res;
};

/** Rows as an Arrow IPC stream. `key` is the Idempotency-Key; a retry of the same rows must send the same one
 *  (`WriteKey`), or they land twice. */
interface RowsWrite {
	table: string;
	arrow: Uint8Array;
	key: string;
}

/** Creates a table from its first rows, or fills one that was only declared. Needs `can_create_table` on the
 * parent namespace. It refreshes nothing, so its caller must (`tablesChanged`). */
export const createTableWithRows = command(
	({ table }: RowsWrite) => `Create table ${catalogPath(table)} with rows`,
	'unchecked',
	async ({ table, arrow, key }: RowsWrite) =>
		requestBytes(`v1/table/${enc(table)}/create`, arrow as BodyInit, key),
);

/** Appends rows. Needs `can_write_data`. A table that was only declared answers 404: its first rows go through
 * {@link createTableWithRows}. */
export const insertRows = command(
	({ table }: RowsWrite) => `Insert rows into table ${catalogPath(table)}`,
	'unchecked',
	async ({ table, arrow, key }: RowsWrite) =>
		requestBytes(`v1/table/${enc(table)}/insert?mode=append`, arrow as BodyInit, key),
);

/** The types a column can be changed to, spelled as the catalog's describe spells them. The catalog answers 400
 * for a cast Lance cannot do. */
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

export const UpdateRowsResponseSchema = mirrors<components['schemas']['UpdateTableResponse']>()(
	v.object({
		transaction_id: optionalText,
		updated_rows: v.number(),
		version: v.number(),
	}),
);
export type UpdateRowsResult = v.InferOutput<typeof UpdateRowsResponseSchema>;

/** The spec's delete answers no row count. */
export const DeleteRowsResponseSchema = mirrors<components['schemas']['DeleteFromTableResponse']>()(
	v.object({
		transaction_id: optionalText,
		version: v.optional(v.nullable(v.number())),
	}),
);
export type DeleteRowsResult = v.InferOutput<typeof DeleteRowsResponseSchema>;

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
