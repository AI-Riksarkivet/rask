// A table's last maintenance pass, what maintenance is due on it, its deletion protection, and its schema at a
// version.
import * as v from 'valibot';
import type { components } from '#lib/api/generated/catalog.ts';
import type { ApiResult } from '#lib/api/client.ts';
import { mirrors } from '#lib/api/mirrors.ts';
import { catalogPath } from '#lib/catalog-trail.ts';
import { catalogJSON, parsed } from '#lib/doors.ts';
import { command, query } from '#lib/reads.svelte.ts';
import { TableDescribeSchema } from '../catalog';
import { ProtectionSchema, type Protection } from '../protection.svelte.ts';
import type { SchemaField } from '../table-detail/type-name';
import { tableListsChanged } from './catalog.api.ts';

const enc = encodeURIComponent;

/** A maintenance pass's outcome. It leaves out the failure's own message, which is only in maintenance's log. */
export const LastPassSchema = mirrors<components['schemas']['LastMaintenancePass']>()(
	v.object({
		attempted_at: v.string(),
		/** `declined`: the pass left the table, or a branch of it, alone, and `summary` says why. */
		outcome: v.picklist(['ok', 'failed', 'declined']),
		summary: v.string(),
		consecutive_failures: v.number(),
		error_class: v.optional(v.nullable(v.string())),
		failed_at: v.optional(
			v.nullable(
				v.picklist(['open', 'refs', 'maintain', 'auto_cleanup', 'committed files', 'pass']),
			),
		),
		/** The last pass that removed anything, which may be an earlier one. */
		last_removal: v.optional(
			v.nullable(v.object({ at: v.string(), versions: v.number(), bytes: v.number() })),
		),
	}),
);
export type LastPass = v.InferOutput<typeof LastPassSchema>;

/** The table's last maintenance pass, or `null` when none ran or the reader may not describe the table. */
export const readLastPass = async (table: string): Promise<ApiResult<LastPass | null>> =>
	parsed(
		await catalogJSON(`/management/v1/table/${enc(table)}/tasks`),
		v.pipe(
			v.looseObject({ maintenance: v.optional(v.nullable(LastPassSchema)) }),
			v.transform((tasks) => tasks.maintenance ?? null),
		),
	);

/** {@link readLastPass} as a shared read. */
export const fetchLastPass = query(v.string(), readLastPass);

/** A job of the due list, in the words of Lance's own calls. */
const DueJobSchema = v.variant('operation', [
	v.object({
		operation: v.literal('optimize_indices'),
		options: v.object({
			index_names: v.array(v.string()),
			num_indices_to_merge: v.optional(v.nullable(v.number())),
		}),
	}),
	v.object({
		operation: v.literal('compact'),
		options: v.optional(
			v.object({ target_rows_per_fragment: v.optional(v.nullable(v.number())) }),
			{},
		),
	}),
]);

/** What made a compaction or an index update due on a table. */
export const DueTableSchema = mirrors<components['schemas']['DueTable']>()(
	v.looseObject({
		table: v.string(),
		uuid: v.string(),
		version: v.number(),
		evaluated_at: v.string(),
		policy: v.optional(v.nullable(v.string())),
		compaction: v.optional(
			v.nullable(
				v.object({
					candidate_fragments: v.number(),
					fragments: v.number(),
					tasks: v.number(),
					target_rows_per_fragment: v.optional(v.nullable(v.number())),
				}),
			),
		),
		indices: v.optional(
			v.array(
				v.object({
					name: v.string(),
					index_type: v.string(),
					segments: v.number(),
					unindexed_rows: v.number(),
				}),
			),
			[],
		),
		/** In the order they must run. */
		jobs: v.optional(v.array(DueJobSchema), []),
	}),
);
export type DueTable = v.InferOutput<typeof DueTableSchema>;

/** The due list covers the whole estate and has no filter by table, so only its first pages are searched. */
export const DUE_PAGE_LIMIT = 1000;
export const DUE_PAGES = 3;

/** A table's due record. When `complete` is false the list was not read to its end, so no record does not mean
 *  that nothing is due. */
export type TableDue = { record: DueTable | null; complete: boolean };

const DuePageSchema = v.looseObject({
	tables: v.array(DueTableSchema),
	page_token: v.optional(v.nullable(v.string())),
});

/** What is due on `table`. The list holds only tables the reader may maintain, so a reader without `can_maintain`
 *  finds no record. */
export const fetchTableDue = query(v.string(), async (table): Promise<ApiResult<TableDue>> => {
	let token: string | null = null;
	for (let page = 0; page < DUE_PAGES; page += 1) {
		const at: string =
			`/management/v1/maintenance/due?limit=${DUE_PAGE_LIMIT}` +
			(token === null ? '' : `&page_token=${enc(token)}`);
		const answer = parsed(await catalogJSON(at), DuePageSchema);
		if (!answer.ok) return answer;
		const record = answer.data.tables.find((due) => due.table === table);
		if (record) return { ok: true, data: { record, complete: true } };
		token = answer.data.page_token ?? null;
		if (token === null) return { ok: true, data: { record: null, complete: true } };
	}
	return { ok: true, data: { record: null, complete: false } };
});

export const fetchTableProtection = query(
	v.string(),
	async (table): Promise<ApiResult<Protection>> =>
		parsed(await catalogJSON(`/management/v1/table/${enc(table)}/protection`), ProtectionSchema),
);

/** A protected table cannot be dropped until the protection is cleared. */
export const setTableProtection = command(
	({ table, protect }) =>
		`${protect ? 'Protect' : 'Clear the protection of'} table ${catalogPath(table)}`,
	v.object({ table: v.string(), protect: v.boolean() }),
	async ({ table, protect }): Promise<ApiResult<Protection>> => {
		const result = parsed(
			await catalogJSON(`/management/v1/table/${enc(table)}/protection`, {
				method: 'POST',
				body: JSON.stringify({ protected: protect }),
			}),
			ProtectionSchema,
		);
		fetchTableProtection.refreshIfRead(table);
		tableListsChanged(table);
		return result;
	},
);

/** The table's fields at `version` of its main branch. */
export const fetchSchemaAt = query(
	v.object({ table: v.string(), version: v.number() }),
	async ({ table, version }): Promise<ApiResult<SchemaField[]>> =>
		parsed(
			// Without the flag the catalog answers no schema.
			await catalogJSON(`/v1/table/${enc(table)}/describe?load_detailed_metadata=true`, {
				method: 'POST',
				body: JSON.stringify({ version }),
			}),
			v.pipe(
				TableDescribeSchema,
				v.transform((described) => described.schema?.fields),
				v.array(v.unknown(), 'the answer holds no schema'),
				v.transform((fields) => fields as SchemaField[]),
			),
		),
);
