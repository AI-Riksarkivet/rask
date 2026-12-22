// How a row of a table's commit log reads as "what changed".
import type { HistoryRow } from './catalog';

/** The colour of an operation's chip. */
export type OpTone = 'append' | 'delete' | 'rewrite' | 'schema' | 'index' | 'restore' | 'unknown';

const OP_TONES: Record<string, OpTone> = {
	append: 'append',
	overwrite: 'rewrite',
	update: 'rewrite',
	delete: 'delete',
	merge: 'schema',
	project: 'schema',
	rewrite: 'index',
	compact: 'index',
	createindex: 'index',
	restore: 'restore',
	updateconfig: 'schema',
	datareplacement: 'rewrite',
};

/** `unknown` for a transaction that could not be read and for an operation a later Lance adds. */
export function opTone(operation: string | null | undefined): OpTone {
	if (!operation) return 'unknown';
	return OP_TONES[operation.toLowerCase()] ?? 'unknown';
}

/** The keys the log has a column for; every other key is a detail of the transaction. */
const ROW_KEYS = new Set([
	'version',
	'timestamp',
	'operation',
	'author',
	'job',
	'job_namespace',
	'run_id',
]);

/** One piece of the "what changed" cell, in monospace where it is a value such as a predicate. */
export type ChangeBit = { text: string; mono?: boolean };

const plural = (n: number, one: string, many = `${one}s`) => `${n} ${n === 1 ? one : many}`;

/** A detail's count: the catalog sends a list's length; a list is counted here. */
function count(value: unknown): number | null {
	if (typeof value === 'number' && Number.isFinite(value)) return value;
	if (Array.isArray(value)) return value.length;
	return null;
}

function text(value: unknown): string | null {
	if (typeof value === 'string' && value.trim() !== '') return value;
	return null;
}

/** The index names in a detail, when it is a list. */
function indexNames(value: unknown): string[] {
	if (!Array.isArray(value)) return [];
	return value
		.map((entry) =>
			entry && typeof entry === 'object' && 'name' in entry
				? String((entry as { name: unknown }).name)
				: typeof entry === 'string'
					? entry
					: '',
		)
		.filter((name) => name !== '');
}

/** What a version changed, read from whichever details the row carries. A zero is left out: Lance reports
 * `fields_modified: 0` for an update that did change a column. */
export function summarizeChange(row: HistoryRow): ChangeBit[] {
	const bits: ChangeBit[] = [];
	const push = (text: string, mono = false) => bits.push(mono ? { text, mono } : { text });
	const detail = row as Record<string, unknown>;

	const predicate = text(detail.predicate);
	if (predicate) push(`where ${predicate}`, true);

	const mode = text(detail.update_mode);
	if (mode) push(mode);

	// The version a `Restore` brought back; the row's own `version` is the new one it made.
	const restored = count(detail.restored_from);
	if (restored !== null) push(`restored v${restored}`);

	const fields = count(detail.fields_modified);
	if (fields !== null && fields > 0) push(`${plural(fields, 'field')} rewritten`);

	const added = indexNames(detail.new_indices);
	const addedCount = count(detail.new_indices);
	if (added.length > 0) push(`index ${added.join(', ')}`, true);
	else if (addedCount !== null && addedCount > 0) push(plural(addedCount, 'index', 'indices'));
	const droppedIndexes = count(detail.removed_indices);
	if (droppedIndexes !== null && droppedIndexes > 0)
		push(`-${plural(droppedIndexes, 'index', 'indices')}`);

	const groups = count(detail.groups);
	if (groups !== null && groups > 0) push(plural(groups, 'rewrite group'));

	const fragments = count(detail.fragments);
	if (fragments !== null && fragments > 0) push(plural(fragments, 'fragment'));
	const newFragments = count(detail.new_fragments);
	if (newFragments !== null && newFragments > 0) push(`+${plural(newFragments, 'fragment')}`);
	const updatedFragments = count(detail.updated_fragments);
	if (updatedFragments !== null && updatedFragments > 0)
		push(`${plural(updatedFragments, 'fragment')} rewritten`);
	const removed = count(detail.removed_fragment_ids) ?? 0;
	const deleted = count(detail.deleted_fragment_ids) ?? 0;
	if (removed + deleted > 0) push(`-${plural(removed + deleted, 'fragment')}`);

	if (detail.schema_set === true) push('schema set');
	return bits;
}

/** Every detail of the transaction as the catalog sent it. */
export function rawFields(row: HistoryRow): { key: string; value: string }[] {
	return Object.entries(row as Record<string, unknown>)
		.filter(([key]) => !ROW_KEYS.has(key))
		.map(([key, value]) => ({ key, value: value === null ? 'null' : String(value) }));
}

/** A commit time as epoch ms, or `null` when it names no offset. Show such a time as it is written: it is the
 * writer's clock, and `Date` would read it as the browser's. */
export function committedAt(timestamp: string | null | undefined): number | null {
	if (!timestamp || !/(Z|[+-]\d{2}:?\d{2})$/.test(timestamp)) return null;
	const ms = Date.parse(timestamp);
	return Number.isNaN(ms) ? null : ms;
}

/** One row of the commit log as it is shown. */
export type LogRow = {
	version: number;
	txn: HistoryRow;
	/** Epoch ms, or `null` when the time names no offset. */
	committed: number | null;
	/** The time as written, when it names no offset. */
	naive: string | null;
	/** Who committed it; `null` where the catalog recorded nobody. */
	author: string | null;
	/** The job and run the writer named. */
	job: string | null;
	jobNamespace: string | null;
	runId: string | null;
	refs: string[];
	operation: string | null;
	change: ChangeBit[];
	schemaChange: boolean;
};
