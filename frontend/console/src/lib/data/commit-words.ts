// What a version did to its table, in words, from the catalog's own name for the operation where it recorded one, else
// from Lance's.
import { capitalised } from '#lib/capitalised.ts';
import { shortMoment } from '#lib/moment.ts';
import { figure, plural } from '#lib/plural.ts';
import type { HistoryRow } from './catalog.ts';

/** What people look for first, the rows, comes first. */
export const KINDS = [
	'created',
	'cloned',
	'added',
	'replaced',
	'changed',
	'deleted',
	'columns-added',
	'columns-changed',
	'columns-removed',
	'restored',
	'index-built',
	'index-removed',
	'compacted',
	'properties',
	'unnamed',
] as const;
export type CommitKind = (typeof KINDS)[number];

export const KIND_WORDS: Readonly<Record<CommitKind, string>> = {
	created: 'Table created',
	cloned: 'Cloned from another table',
	added: 'Rows added',
	replaced: 'All rows replaced',
	changed: 'Rows changed',
	deleted: 'Rows deleted',
	'columns-added': 'Columns added',
	'columns-changed': 'Columns changed',
	'columns-removed': 'Columns removed',
	restored: 'Restored',
	'index-built': 'Index built',
	'index-removed': 'Index removed',
	compacted: 'Files compacted',
	properties: 'Properties changed',
	unnamed: 'Change not recorded',
};

const RECORDED: Readonly<Record<string, CommitKind>> = {
	create_table: 'created',
	insert: 'added',
	overwrite_table: 'replaced',
	merge_insert: 'changed',
	update: 'changed',
	delete: 'deleted',
	add_columns: 'columns-added',
	alter_columns: 'columns-changed',
	drop_columns: 'columns-removed',
	restore_table: 'restored',
	create_index: 'index-built',
	drop_index: 'index-removed',
	compact_table: 'compacted',
	update_field_metadata: 'properties',
	update_schema_metadata: 'properties',
};

/** Lance has one name for removing a column and for renaming it, and one for building an index and removing it. */
const LANCE: Readonly<Record<string, CommitKind>> = {
	Clone: 'cloned',
	Overwrite: 'replaced',
	Append: 'added',
	Update: 'changed',
	DataReplacement: 'changed',
	Delete: 'deleted',
	Merge: 'columns-added',
	Project: 'columns-changed',
	Restore: 'restored',
	CreateIndex: 'index-built',
	Rewrite: 'compacted',
	// A compaction's own first version, which numbers the files that its `Rewrite` writes.
	ReserveFragments: 'compacted',
	UpdateConfig: 'properties',
};

type Commit = Pick<HistoryRow, 'version' | 'operation' | 'recorded_operation' | 'data_change'>;

/** Whether a version wrote a column's files again with the values they held. */
const keepsValues = ({ operation, data_change }: Commit): boolean =>
	operation === 'DataReplacement' && data_change === false;

export function kindOf(commit: Commit): CommitKind {
	const recorded = RECORDED[commit.recorded_operation ?? ''];
	if (recorded !== undefined) return recorded;
	if (commit.version === 1 && commit.operation === 'Overwrite') return 'created';
	if (keepsValues(commit)) return 'compacted';
	return LANCE[commit.operation ?? ''] ?? 'unnamed';
}

/** The operations that make no version, which the feed of commits tells too. */
const PLACED: Readonly<Record<string, string>> = {
	declare_table: 'Table declared',
	register_table: 'Table registered',
	rename_table: 'Table renamed',
};

/** What a commit of the feed did, by the catalog's name for the operation. */
export function operationWords(operation: string): string {
	const recorded = RECORDED[operation];
	if (recorded !== undefined) return KIND_WORDS[recorded];
	return PLACED[operation] ?? capitalised(operation.replaceAll('_', ' '));
}

const COLUMN_KINDS: ReadonlySet<CommitKind> = new Set([
	'columns-added',
	'columns-changed',
	'columns-removed',
]);
export const changesColumns = (commit: Commit): boolean => COLUMN_KINDS.has(kindOf(commit));

const UPKEEP: ReadonlySet<CommitKind> = new Set([
	'index-built',
	'index-removed',
	'compacted',
	'properties',
]);
/** Whether a version left the rows and the columns as they were, so that no table went into it. */
export const isUpkeep = (commit: Commit): boolean => UPKEEP.has(kindOf(commit));

/** A detail of the row that Lance names, as a number. */
function detail(row: HistoryRow, name: string): number | null {
	const value = row[name];
	return typeof value === 'number' ? value : null;
}

/** The files that Lance names of an update or a merge. One that matched no row is committed too, and names none. */
const FILES_TOUCHED = ['updated_fragments', 'new_fragments', 'removed_fragment_ids'] as const;

/** What one version did, as the title of its row and of its page. */
export function didWords(row: HistoryRow): string {
	const kind = kindOf(row);
	const changed = row.rows_changed ?? null;
	const from = detail(row, 'restored_from');
	if (kind === 'restored' && from !== null) return `Went back to v${from}`;
	if (keepsValues(row)) return 'Files written again';
	if (kind === 'deleted' && changed === 0) return 'No rows deleted';
	if (kind === 'changed' && FILES_TOUCHED.every((name) => detail(row, name) === 0))
		return 'No rows changed';
	if (row.recorded_operation === 'merge_insert' && changed !== null && changed > 0)
		return 'Rows added or changed';
	return KIND_WORDS[kind];
}

/** A version in a list to pick from: `v12 · Rows added · 22 Dec, 03:14`. */
export const versionLabel = (row: HistoryRow): string =>
	[`v${row.version}`, didWords(row), ...(row.timestamp ? [shortMoment(row.timestamp)] : [])].join(
		' · ',
	);

/** `+120` or `−14` rows; empty where a version changed no count, or the count is not known. */
export function rowsChanged(row: HistoryRow): string {
	const changed = row.rows_changed ?? 0;
	if (changed === 0) return '';
	return changed > 0 ? `+${figure(changed)}` : `−${figure(-changed)}`;
}

/** Where a compaction's files went. It writes two versions, of which the first only reserves numbers for the files that
 *  the second, a `Rewrite`, writes. One that only takes deleted rows out of a file leaves as many files. */
export function filesMerged(row: HistoryRow): string {
	const files = row.files ?? null;
	const changed = row.files_changed ?? null;
	const same = 'The rows and the columns are the same.';
	const written = row.replacements ?? null;
	if (keepsValues(row) && written !== null)
		return `${plural(written, 'file')} ${written === 1 ? 'was' : 'were'} written again. ${same}`;
	if (files === null || changed === null)
		return `Small files were merged into larger ones. ${same}`;
	if (changed !== 0) return `${plural(files - changed, 'file')} became ${figure(files)}. ${same}`;
	const held = `It has ${plural(files, 'file')}, as many as v${row.version - 1}.`;
	return row.operation === 'Rewrite'
		? `Files were written again. ${held} ${same}`
		: `${held} A compaction writes two versions, and the first only reserves numbers for the files that the second writes. ${same}`;
}

const AND = new Intl.ListFormat('en-GB', { type: 'conjunction' });
/** More than this many are not named one by one. */
const NAMED = 12;
const inShort = (words: readonly string[]): string =>
	AND.format(
		words.length <= NAMED
			? words
			: [...words.slice(0, NAMED), `${figure(words.length - NAMED)} more`],
	);

/** The versions as runs of consecutive ones, oldest first, both ends included. */
export function runsOf(versions: readonly number[]): { first: number; last: number }[] {
	const runs: { first: number; last: number }[] = [];
	for (const version of versions.toSorted((a, b) => a - b)) {
		const run = runs.at(-1);
		if (run?.last === version - 1) run.last = version;
		else runs.push({ first: version, last: version });
	}
	return runs;
}

/** `v1 to v5 and v7`. */
export const versionsInWords = (versions: readonly number[]): string =>
	inShort(
		runsOf(versions).flatMap(({ first, last }) => {
			if (first === last) return [`v${first}`];
			return last === first + 1 ? [`v${first}`, `v${last}`] : [`v${first} to v${last}`];
		}),
	);

/** Whether a version is the first that its table had. A clone's history begins at the version it was made of. */
export const isFirst = (row: HistoryRow): boolean => row.version === 1 || kindOf(row) === 'cloned';

/** Which versions a tag keeps from a clean-up: `A tag keeps v6 (audited) and v8 (release).` */
export function keptByTags(tags: Readonly<Record<string, number>>): string {
	const kept = Object.entries(tags)
		.toSorted(([, a], [, b]) => a - b)
		.map(([tag, version]) => `v${version} (${tag})`);
	return kept.length === 0 ? '' : `A tag keeps ${inShort(kept)}.`;
}

/** How many rows a version holds, and how that compares with the version before it. */
export function rowsHeld(row: HistoryRow): string {
	if (row.rows === null || row.rows === undefined) return 'How many rows it holds is not recorded.';
	const held = `It holds ${plural(row.rows, 'row')}`;
	if (isFirst(row)) return `${held}.`;
	const before = `v${row.version - 1}`;
	const changed = row.rows_changed;
	if (changed === null || changed === undefined)
		return `${held}. ${before} is gone, so how many it added or removed is not known.`;
	if (changed === 0) return `${held}, as many as ${before}.`;
	return `${held}, ${figure(Math.abs(changed))} ${changed > 0 ? 'more' : 'fewer'} than ${before}.`;
}

/** The fields of a version that its page shows in words. */
const SHOWN = new Set([
	'version',
	'timestamp',
	'author',
	'job',
	'job_namespace',
	'run_id',
	'rows',
	'rows_changed',
]);

/** Every other field, as the catalog sent it. */
export function rawFields(row: HistoryRow): { key: string; value: string }[] {
	return Object.entries(row)
		.filter(([key]) => !SHOWN.has(key))
		.map(([key, value]) => ({ key, value: String(value) }));
}
