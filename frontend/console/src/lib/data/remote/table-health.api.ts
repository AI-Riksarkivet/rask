// What the table page reads about the table's health and settings, from doors the catalog already serves:
// the last maintenance pass (the table's `tasks` door), what is due on it (the estate's maintenance due list),
// its deletion protection (read and set at its protection door), and its schema at a given version (the
// spec's `describe`, which takes a version). Nothing here adds a write the catalog did not already offer.
import * as v from 'valibot';
import type { components } from '#lib/api/generated/catalog.ts';
import type { ApiResult } from '#lib/api/client.ts';
import { mirrors } from '#lib/api/mirrors.ts';
import { catalogJSON, parsed } from '#lib/doors.ts';
import { command, query } from '#lib/reads.svelte.ts';
import { TableDescribeSchema } from '../catalog';
import type { SchemaField } from '../table-detail/type-name';

const enc = encodeURIComponent;

/** The last maintenance pass of the table its name holds now (`LastMaintenancePass`): never the failure's own
 *  message, which stays in maintenance's log, only its class, the step and a fixed summary. */
export const LastPassSchema = mirrors<components['schemas']['LastMaintenancePass']>()(
	v.object({
		attempted_at: v.string(),
		outcome: v.picklist(['ok', 'failed']),
		summary: v.string(),
		consecutive_failures: v.number(),
		error_class: v.optional(v.nullable(v.string())),
		failed_at: v.optional(
			v.nullable(
				v.picklist(['open', 'refs', 'maintain', 'auto_cleanup', 'committed files', 'pass']),
			),
		),
	}),
);
export type LastPass = v.InferOutput<typeof LastPassSchema>;

/** The table's last maintenance pass, or `null` when none ran or the reader may not describe the table. */
export const fetchLastPass = query(v.string(), async (table): Promise<ApiResult<LastPass | null>> =>
	parsed(
		await catalogJSON(`/management/v1/table/${enc(table)}/tasks`),
		v.pipe(
			v.looseObject({ maintenance: v.optional(v.nullable(LastPassSchema)) }),
			v.transform((tasks) => tasks.maintenance ?? null),
		),
	),
);

/** One record of the due list (`DueTable`): what made a compaction or an index optimize due on a table. */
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
	}),
);
export type DueTable = v.InferOutput<typeof DueTableSchema>;

/** How much of the due list one table's view reads: the door pages the whole estate's list in the order of the
 *  tables' uuids and has no filter by table, so the view reads at most `DUE_PAGES` pages of `DUE_PAGE_LIMIT`
 *  records and says when it stopped before the end. */
export const DUE_PAGE_LIMIT = 1000;
export const DUE_PAGES = 3;

/** What the due list says of one table: its record, or none; `complete` is false when the list goes on past
 *  what was read, so "nothing due" is never claimed from a part of the list. */
export type TableDue = { record: DueTable | null; complete: boolean };

const DuePageSchema = v.looseObject({
	tables: v.array(DueTableSchema),
	page_token: v.optional(v.nullable(v.string())),
});

/** The due record of `table`, from at most `DUE_PAGES` pages of the due list. The door lists only the tables
 *  the reader may maintain (`can_maintain`), so a reader who may not maintain the table finds none. */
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

/** The deletion-protection flag (`ProtectionResponse`), read by whoever may set it: the table's owner. */
export const ProtectionSchema = mirrors<components['schemas']['ProtectionResponse']>()(
	v.object({
		id: v.string(),
		protected: v.boolean(),
		set_by: v.optional(v.nullable(v.string())),
	}),
);
export type Protection = v.InferOutput<typeof ProtectionSchema>;

export const fetchTableProtection = query(
	v.string(),
	async (table): Promise<ApiResult<Protection>> =>
		parsed(await catalogJSON(`/management/v1/table/${enc(table)}/protection`), ProtectionSchema),
);

/** Arm or clear the table's deletion protection: a protected table refuses a drop until it is cleared. */
export const setTableProtection = command(
	({ table, protect }) =>
		protect ? `Protect table ${table} from a drop` : `Clear the drop protection of table ${table}`,
	v.object({ table: v.string(), protect: v.boolean() }),
	async ({ table, protect }): Promise<ApiResult<Protection>> =>
		parsed(
			await catalogJSON(`/management/v1/table/${enc(table)}/protection`, {
				method: 'POST',
				body: JSON.stringify({ protected: protect }),
			}),
			ProtectionSchema,
		),
);

/** The table's schema at `version` of its main branch: the spec's `describe`, which names a version. */
export const fetchSchemaAt = query(
	v.object({ table: v.string(), version: v.number() }),
	async ({ table, version }): Promise<ApiResult<SchemaField[]>> =>
		parsed(
			await catalogJSON(`/v1/table/${enc(table)}/describe`, {
				method: 'POST',
				body: JSON.stringify({ version }),
			}),
			v.pipe(
				TableDescribeSchema,
				v.transform((described) => (described.schema?.fields ?? []) as SchemaField[]),
			),
		),
);
