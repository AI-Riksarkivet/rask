/**
 * A table's lineage as one graph: the tables it was written from, those written from it, and between two of them the
 * job that read the one and wrote the other.
 *
 * The catalog leaves out a table that the reader may not see or that is gone for good, with every link that touches it.
 * A table reached only through such a one is marked `via_hidden` and has no depth.
 */
import * as v from 'valibot';
import type { components } from '#lib/api/generated/catalog.ts';
import { mirrors } from '#lib/api/mirrors.ts';

/** The catalog's limits. */
export const LINEAGE_MAX_DEPTH = 20;
const LINEAGE_MAX_TABLES = 500;

const LinkCommitSchema = mirrors<components['schemas']['LinkCommit']>()(
	v.object({
		ref: v.optional(v.nullable(v.string())),
		version: v.number(),
		author: v.optional(v.nullable(v.string())),
		committed_at: v.string(),
		job_namespace: v.optional(v.nullable(v.string())),
		job: v.optional(v.nullable(v.string())),
	}),
);
/** The newest commit that declared a link. */
export type LinkCommit = v.InferOutput<typeof LinkCommitSchema>;

const LineageLinkSchema = mirrors<components['schemas']['LineageLink']>()(
	v.object({
		output: v.string(),
		input: v.string(),
		commit: v.optional(v.nullable(LinkCommitSchema)),
	}),
);

const LineageTableSchema = mirrors<components['schemas']['LineageTable']>()(
	v.object({
		uuid: v.string(),
		name: v.string(),
		standing: v.boolean(),
		depth: v.nullable(v.number()),
		via_hidden: v.optional(v.boolean(), false),
	}),
);

export const TableLineageSchema = mirrors<components['schemas']['TableLineage']>()(
	v.object({
		table: v.string(),
		uuid: v.string(),
		direction: v.picklist(['upstream', 'downstream']),
		depth: v.number(),
		tables: v.array(LineageTableSchema),
		links: v.array(LineageLinkSchema),
		complete: v.boolean(),
	}),
);
export type TableLineage = v.InferOutput<typeof TableLineageSchema>;
export type LineageDirection = TableLineage['direction'];

export type LineageTable = {
	uuid: string;
	/** Its current name, or the last one recorded. */
	name: string;
	/** False for a table that is gone; its name may now be another table's. */
	standing: boolean;
};

/** One table written from another. */
type Link = {
	input: string;
	output: string;
	/** `null` for a table and its clone, which no commit declares. */
	commit: LinkCommit | null;
	/** How many steps from the page's table: a link of 1 touches it. Infinite where only a table that is not shown leads
	 *  to it. */
	away: number;
};

/** A job, or whoever wrote without naming one, with the tables it read and those it wrote from all of them. */
export type LineageJob = {
	id: string;
	/** `null` where none was named. */
	job: string | null;
	namespace: string | null;
	author: string | null;
	inputs: ReadonlySet<string>;
	/** The newest commit on each table written, by the table's uuid. */
	wrote: ReadonlyMap<string, LinkCommit>;
};

export type Lineage = {
	/** The page's own table. */
	root: LineageTable;
	/** Every table, the page's own among them, by its uuid. */
	tables: ReadonlyMap<string, LineageTable>;
	links: readonly Link[];
	jobs: readonly LineageJob[];
	/** The tables that only one not shown joins to the page's table, each with the way the data flows. */
	apart: readonly { source: string; target: string }[];
	/** The steps to the farthest link. */
	steps: number;
};

const newer = (one: LinkCommit, other: LinkCommit | undefined): boolean =>
	other === undefined || Date.parse(one.committed_at) > Date.parse(other.committed_at);

/** One entry for each table written and job, and one for the same job on several tables where it read the same ones. */
function jobsOf(links: readonly Link[]): LineageJob[] {
	type Draft = LineageJob & { inputs: Set<string>; wrote: Map<string, LinkCommit> };
	const perTable = new Map<string, Draft>();
	for (const { input, output, commit } of links) {
		if (commit === null) continue;
		const job = commit.job ?? null;
		const author = commit.author ?? null;
		const namespace = commit.job_namespace ?? null;
		const id = `${job === null ? `by ${author}` : `${namespace}/${job}`} into ${output}`;
		const entry = perTable.get(id) ?? {
			id,
			job,
			namespace,
			author,
			inputs: new Set(),
			wrote: new Map(),
		};
		entry.inputs.add(input);
		if (newer(commit, entry.wrote.get(output))) entry.wrote.set(output, commit);
		perTable.set(id, entry);
	}
	const joined = new Map<string, Draft>();
	for (const entry of perTable.values()) {
		// Two writes without a job are not known to be one piece of work.
		const key =
			entry.job === null
				? entry.id
				: `${entry.namespace}/${entry.job} from ${[...entry.inputs].toSorted().join(' ')}`;
		const same = joined.get(key);
		if (same === undefined) joined.set(key, entry);
		else for (const [output, commit] of entry.wrote) same.wrote.set(output, commit);
	}
	return [...joined.values()];
}

/** Every table that links join to `start`, whichever way the data flows. */
function reached(start: string, links: readonly { source: string; target: string }[]): Set<string> {
	const near = new Map<string, string[]>();
	for (const { source, target } of links) {
		near
			.set(source, near.get(source) ?? [])
			.get(source)
			?.push(target);
		near
			.set(target, near.get(target) ?? [])
			.get(target)
			?.push(source);
	}
	const seen = new Set([start]);
	for (const at of seen) for (const next of near.get(at) ?? []) seen.add(next);
	return seen;
}

/** A table's two lineage answers as one; `null` for one that could not be read. */
export function lineageOf(
	upstream: TableLineage | null,
	downstream: TableLineage | null,
): Lineage | null {
	const answers = [upstream, downstream].filter((answer) => answer !== null);
	const [first] = answers;
	if (first === undefined) return null;
	const root: LineageTable = { uuid: first.uuid, name: first.table, standing: true };
	const tables = new Map([[root.uuid, root]]);
	const links = new Map<string, Link>();
	const apart: { source: string; target: string }[] = [];
	for (const { tables: found, links: between, direction } of answers) {
		const depth = new Map<string, number>([[root.uuid, 0]]);
		for (const table of found) {
			if (!tables.has(table.uuid))
				tables.set(table.uuid, {
					uuid: table.uuid,
					name: table.name,
					standing: table.standing,
				});
			if (table.depth !== null) depth.set(table.uuid, table.depth);
		}
		for (const { input, output, commit = null } of between) {
			const nearest = Math.min(depth.get(input) ?? Infinity, depth.get(output) ?? Infinity);
			const id = `${input}>${output}`;
			const away = Math.min(nearest + 1, links.get(id)?.away ?? Infinity);
			links.set(id, { input, output, commit, away });
		}
		for (const { uuid, via_hidden } of found) {
			const leads = between.some(({ input, output }) =>
				direction === 'upstream' ? input === uuid : output === uuid,
			);
			if (via_hidden && !leads)
				apart.push(
					direction === 'upstream'
						? { source: uuid, target: root.uuid }
						: { source: root.uuid, target: uuid },
				);
		}
	}
	const all = [...links.values()];
	const joins = all.map(({ input, output }) => ({ source: input, target: output }));
	// Tables that lead only to one another in a ring, behind one that is not shown, are not joined to the rest yet.
	let joined = reached(root.uuid, [...joins, ...apart]);
	for (const uuid of tables.keys()) {
		if (joined.has(uuid)) continue;
		const above = upstream?.tables.some((table) => table.uuid === uuid) === true;
		apart.push(above ? { source: uuid, target: root.uuid } : { source: root.uuid, target: uuid });
		joined = reached(root.uuid, [...joins, ...apart]);
	}
	return {
		root,
		tables,
		links: all,
		jobs: jobsOf(all),
		apart,
		steps: Math.max(0, ...all.map(({ away }) => away).filter(Number.isFinite)),
	};
}

/** Whether the catalog stopped at one of its limits. */
export const stoppedShort = ({ tables, depth }: TableLineage): boolean =>
	tables.length >= LINEAGE_MAX_TABLES || tables.some((table) => (table.depth ?? 0) >= depth);

export type LineageArrow = {
	id: string;
	source: string;
	target: string;
	/** What it says: the commit that a job made of a table, or in words why no job stands there. */
	says: { commit: LinkCommit; table: LineageTable } | 'clone' | 'apart' | null;
	/** From a table to a job that writes it too. */
	back: boolean;
};

export type LineageDrawing = {
	tables: LineageTable[];
	jobs: LineageJob[];
	arrows: LineageArrow[];
};

/** What lies within some steps of the page's table; everything for `Infinity`. */
export function within(lineage: Lineage, steps: number): LineageDrawing {
	const { root, tables, links, jobs, apart } = lineage;
	const arrows = new Map<string, LineageArrow>();
	const draw = (source: string, target: string, says: LineageArrow['says'], back = false): void => {
		const id = `${source}>${target}`;
		arrows.set(id, { id, source, target, says, back });
	};
	for (const { input, output, commit, away } of links) {
		if (away > steps) continue;
		if (commit === null) {
			draw(input, output, 'clone');
			continue;
		}
		const job = jobs.find((entry) => entry.inputs.has(input) && isJobOf(entry, commit, output));
		const table = tables.get(output);
		const made = job?.wrote.get(output);
		if (job === undefined || table === undefined || made === undefined) continue;
		draw(input, job.id, null, job.wrote.has(input));
		draw(job.id, output, { commit: made, table });
	}
	if (steps === Infinity) for (const { source, target } of apart) draw(source, target, 'apart');
	const ends = new Set([root.uuid, ...[...arrows.values()].flatMap((a) => [a.source, a.target])]);
	return {
		tables: [...tables.values()]
			.filter(({ uuid }) => ends.has(uuid))
			.toSorted((a, b) => a.name.localeCompare(b.name)),
		jobs: jobs.filter(({ id }) => ends.has(id)),
		arrows: [...arrows.values()],
	};
}

const isJobOf = (entry: LineageJob, commit: LinkCommit, output: string): boolean =>
	entry.wrote.has(output) &&
	entry.job === (commit.job ?? null) &&
	entry.namespace === (commit.job_namespace ?? null) &&
	(entry.job !== null || entry.author === (commit.author ?? null));

/** What the sentence above the graph says of the page's own table. */
export type LineageSummary = {
	/** How many other tables it was written from. */
	sources: number;
	/** Whether a write of it read an earlier version of itself. */
	readItself: boolean;
	/** The table that it is a clone of. */
	cloneOf: LineageTable | null;
	/** The jobs that wrote it from them, each once. */
	jobs: string[];
	/** Whether a write of it from them named no job. */
	someUnnamed: boolean;
	/** When the newest of those writes was made. */
	last: string | null;
	/** How many other tables were written from it, or are its clones. */
	written: number;
};

export function summaryOf({ root, tables, links }: Lineage): LineageSummary {
	const into = links.filter(({ output }) => output === root.uuid);
	const commits = into.map(({ commit }) => commit).filter((commit) => commit !== null);
	const newest = commits.toSorted((a, b) => (newer(a, b) ? -1 : 1))[0];
	// A clone of a clone reads files of both, so it is linked to both. It was made of the one that the other did not
	// come from.
	const cloned = into.filter(({ commit }) => commit === null).map(({ input }) => input);
	const cloneOf =
		cloned.find((one) => !links.some((l) => l.input === one && cloned.includes(l.output))) ??
		cloned[0];
	return {
		sources: into.filter(({ input, commit }) => input !== root.uuid && commit !== null).length,
		readItself: into.some(({ input }) => input === root.uuid),
		cloneOf: (cloneOf !== undefined && tables.get(cloneOf)) || null,
		jobs: [...new Set(commits.map(({ job }) => job).filter((job) => job != null))],
		someUnnamed: commits.some(({ job }) => job == null),
		last: newest?.committed_at ?? null,
		written: links.filter(({ input, output }) => input === root.uuid && output !== root.uuid)
			.length,
	};
}
