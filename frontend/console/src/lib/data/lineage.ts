/**
 * A TABLE'S LINEAGE (ADR 0231): what it was written from and what was written from it, as the
 * catalog's `upstream` and `downstream` doors answer the signed-in reader, drawn as one graph with
 * data flowing left to right: the tables it was written from on the left, the table in the middle,
 * what was written from it on the right.
 *
 * Every table the graph names is one the door answered: a table the reader may not see is left out
 * by the catalog with every link that touches it, and the graph draws nothing in its place. A table
 * the door marks `via_hidden` (reached only through one the reader may not see) is drawn with a
 * broken edge towards the table of the page, standing for "at least one table you cannot see", and
 * it carries no depth, so its column is placed from the links the reader can see.
 */
import * as v from 'valibot';
import type { Edge, Node } from '@xyflow/svelte';
import type { components } from '#lib/api/generated/catalog.ts';
import { mirrors } from '#lib/api/mirrors.ts';
import { layout } from '#lib/flow/layout.ts';

/** The furthest a lineage door walks, and the depth it walks when none is named. */
export const LINEAGE_MAX_DEPTH = 20;

const LinkCommitSchema = mirrors<components['schemas']['LinkCommit']>()(
	v.object({
		ref: v.optional(v.nullable(v.string())),
		version: v.number(),
		operation: v.optional(v.nullable(v.string())),
		author: v.optional(v.nullable(v.string())),
		committed_at: v.string(),
		run_id: v.optional(v.nullable(v.string())),
		job: v.optional(v.nullable(v.string())),
	}),
);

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

export type LineageNodeData = {
	/** The table's name as the door answers it: its name now, or the one it was last recorded under. */
	name: string;
	/** The table of the page. */
	focus: boolean;
	/** False for a table that no longer stands: its name may now be another table's. */
	standing: boolean;
	/** Reached only through a table the reader may not see. */
	viaHidden: boolean;
	/** Its page; absent for the table of the page and for one that no longer stands. */
	href?: string;
};
export type LineageNodeType = Node<LineageNodeData, 'lineage'>;

export type LineageEdgeData = {
	/** Drawn for a path through at least one table the reader may not see; it carries no commit. */
	broken: boolean;
	/** A clone's link, which its registration confirmed and no commit declares. */
	clone: boolean;
	/** The commit's job, else its operation. */
	step: string | null;
	/** The version of the written table the commit made. */
	version: number | null;
	/** The branch the commit wrote, absent for main. */
	branch: string | null;
	run: string | null;
	author: string | null;
	at: string | null;
	/** The commit on the written table's Versions tab; absent with no commit, or once that table no
	 *  longer stands. */
	runHref: string | null;
};
export type LineageEdgeType = Edge<LineageEdgeData, 'lineage'>;

export type LineageGraph = { nodes: LineageNodeType[]; edges: LineageEdgeType[] };

/** Room between two columns for an edge's label, and between two rows for a card. */
const PITCH = { column: 420, row: 96 };

/** How many links a broken edge stands for, at the fewest: one hidden table between. */
const BROKEN_SPAN = 2;

type Side = { answer: TableLineage; sign: -1 | 1 };

const NO_COMMIT = {
	step: null,
	version: null,
	branch: null,
	run: null,
	author: null,
	at: null,
	runHref: null,
};

/**
 * The graph of a table's two lineage answers, either of which may be missing (its read failed): one
 * node per table (by uuid, so a renamed table is one node), one edge per link from its input to its
 * output, and a broken edge between the table of the page and each `via_hidden` table no link the
 * reader may see leads towards it. `hrefFor` names a table's page from its name, and `runHrefFor` the
 * commit a link's label names, on the Versions tab of the table it wrote.
 */
export function lineageGraph(
	upstream: TableLineage | null,
	downstream: TableLineage | null,
	hrefFor: (name: string) => string,
	runHrefFor: (name: string, version: number, branch: string | null) => string,
): LineageGraph {
	const sides: Side[] = [];
	if (upstream) sides.push({ answer: upstream, sign: -1 });
	if (downstream) sides.push({ answer: downstream, sign: 1 });
	const first = sides[0];
	if (first === undefined) return { nodes: [], edges: [] };
	const root = first.answer.uuid;

	const tables = new Map<string, { data: LineageNodeData; sign: -1 | 1; depth: number | null }>();
	tables.set(root, {
		data: { name: first.answer.table, focus: true, standing: true, viaHidden: false },
		sign: 1,
		depth: 0,
	});
	for (const { answer, sign } of sides) {
		for (const t of answer.tables) {
			if (tables.has(t.uuid)) continue;
			const data: LineageNodeData = {
				name: t.name,
				focus: false,
				standing: t.standing,
				viaHidden: t.via_hidden,
			};
			if (t.standing) data.href = hrefFor(t.name);
			tables.set(t.uuid, { data, sign, depth: t.depth });
		}
	}

	const edges = new Map<string, LineageEdgeType>();
	for (const { answer } of sides) {
		for (const link of answer.links) {
			if (!tables.has(link.input) || !tables.has(link.output)) continue;
			const id = `${link.input}>${link.output}`;
			if (edges.has(id)) continue;
			const commit = link.commit ?? null;
			const written = tables.get(link.output)?.data;
			edges.set(id, {
				id,
				type: 'lineage',
				source: link.input,
				target: link.output,
				data: commit
					? {
							broken: false,
							clone: false,
							step: commit.job ?? commit.operation ?? null,
							version: commit.version,
							branch: commit.ref ?? null,
							run: commit.run_id ?? null,
							author: commit.author ?? null,
							at: commit.committed_at,
							runHref:
								written?.standing === true
									? runHrefFor(written.name, commit.version, commit.ref ?? null)
									: null,
						}
					: { broken: false, clone: true, ...NO_COMMIT },
			});
		}
	}

	/** The broken edge between the page's table and `uuid`, in the direction the data flows. */
	const breakTo = (uuid: string, sign: -1 | 1): void => {
		const [source, target] = sign < 0 ? [uuid, root] : [root, uuid];
		const id = `${source}>${target}~hidden`;
		edges.set(id, {
			id,
			type: 'lineage',
			source,
			target,
			data: { broken: true, clone: false, ...NO_COMMIT },
		});
	};

	// A link leads towards the page's table from `uuid` when, upstream, something was written from it,
	// and downstream, it was written from something.
	const towardRoot = (uuid: string, sign: -1 | 1, links: TableLineage['links']): string[] =>
		links
			.filter((l) => (sign < 0 ? l.input === uuid : l.output === uuid))
			.map((l) => (sign < 0 ? l.output : l.input))
			.filter((n) => tables.has(n));

	for (const { answer, sign } of sides) {
		for (const t of answer.tables) {
			if (t.via_hidden && towardRoot(t.uuid, sign, answer.links).length === 0)
				breakTo(t.uuid, sign);
		}
	}
	// A ring of `via_hidden` tables that only lead to one another would still float: each that the
	// graph does not join to the page's table gets its own broken edge.
	const joined = connectedTo(root, [...edges.values()]);
	for (const [uuid, t] of tables) {
		if (joined.has(uuid)) continue;
		breakTo(uuid, t.sign);
		for (const n of connectedTo(uuid, [...edges.values()])) joined.add(n);
	}

	// A `via_hidden` table's column: one past the nearest table towards the page's that the reader
	// sees, or past the broken edge's span.
	const distance = new Map<string, number>();
	for (const [uuid, t] of tables) if (t.depth !== null) distance.set(uuid, t.depth);
	for (let pass = 0; pass < tables.size; pass += 1) {
		let moved = false;
		for (const { answer, sign } of sides) {
			for (const t of answer.tables) {
				if (t.depth !== null || tables.get(t.uuid)?.sign !== sign) continue;
				const near = towardRoot(t.uuid, sign, answer.links)
					.map((n) => distance.get(n))
					.filter((d): d is number => d !== undefined);
				const viaBroken = edges.has(
					sign < 0 ? `${t.uuid}>${root}~hidden` : `${root}>${t.uuid}~hidden`,
				)
					? [BROKEN_SPAN]
					: [];
				const best = Math.min(...near.map((d) => d + 1), ...viaBroken);
				if (Number.isFinite(best) && best !== distance.get(t.uuid)) {
					distance.set(t.uuid, best);
					moved = true;
				}
			}
		}
		if (!moved) break;
	}

	const column = new Map<string, number>();
	for (const [uuid, t] of tables) column.set(uuid, t.sign * (distance.get(uuid) ?? BROKEN_SPAN));
	const leftmost = Math.min(0, ...column.values());
	const edgeList = [...edges.values()];
	const placed = layout(
		[...tables.keys()],
		edgeList,
		(uuid) => (column.get(uuid) ?? 0) - leftmost,
		PITCH,
	);

	// The tables reached through a hidden one go in a band below the rest: on a row of their own a broken
	// edge would run behind the visible tables between and read as a link from them.
	const ys = (keep: (t: LineageNodeData) => boolean): number[] =>
		[...tables].filter(([, t]) => keep(t.data)).map(([uuid]) => placed.get(uuid)?.y ?? 0);
	const seenBottom = Math.max(...ys((t) => !t.viaHidden));
	const hiddenTop = Math.min(...ys((t) => t.viaHidden));
	const drop = Number.isFinite(hiddenTop) ? seenBottom + PITCH.row - hiddenTop : 0;

	const nodes: LineageNodeType[] = [...tables].map(([uuid, t]) => {
		const at = placed.get(uuid) ?? { x: 0, y: 0 };
		return {
			id: uuid,
			type: 'lineage',
			position: t.data.viaHidden ? { x: at.x, y: at.y + drop } : at,
			data: t.data,
		};
	});
	return { nodes, edges: edgeList };
}

/** Every node `start` reaches over `edges`, in either direction. */
function connectedTo(start: string, edges: readonly LineageEdgeType[]): Set<string> {
	const near = new Map<string, string[]>();
	for (const e of edges) {
		(near.get(e.source) ?? near.set(e.source, []).get(e.source))?.push(e.target);
		(near.get(e.target) ?? near.set(e.target, []).get(e.target))?.push(e.source);
	}
	const seen = new Set([start]);
	const frontier = [start];
	for (let at = frontier.pop(); at !== undefined; at = frontier.pop()) {
		for (const n of near.get(at) ?? []) {
			if (!seen.has(n)) {
				seen.add(n);
				frontier.push(n);
			}
		}
	}
	return seen;
}
