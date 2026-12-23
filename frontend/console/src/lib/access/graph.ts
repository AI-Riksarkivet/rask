// The graph on Users & roles: the grants stored around a few nodes, or the authorization model. It says what to draw and
// where; `AccessCanvas` draws it.

import { arrange, type Arranged } from '#lib/flow/index.ts';
import { BOOKKEEPING_RELATIONS, CONTAINED_BY, MANAGED_SWITCH } from '../access';
import { kindRank } from './levels.ts';
import { rungNoun } from './rungs.ts';

/** `focus` is what the graph starts from; `dim` is a relation of the model that no grant can name. */
export type NodeRole = 'focus' | 'plain' | 'dim';

export type GraphNode = {
	/** As the store names it: `user:…`, `role:<id>`, `table:<uuid>`. */
	id: string;
	fgaType: string;
	label: string;
	role: NodeRole;
	/** Said when the node is pointed at. */
	via: string | null;
};

/** What an edge states: a person's grant, a role's or a place in one, or that one object holds another. */
export type EdgeKind = 'grant' | 'membership' | 'structural';

export type GraphEdge = {
	id: string;
	source: string;
	target: string;
	label: string;
	kind: EdgeKind;
	/** The condition of a time-boxed grant, drawn so that it does not look permanent. */
	condition?: string | null;
	strong?: boolean;
};

export type TupleLike = {
	user: string;
	relation: string;
	object: string;
	/** What the catalog calls the object. */
	name?: string | null;
	condition?: { name: string } | null;
};

export type BuiltGraph = {
	nodes: GraphNode[];
	edges: GraphEdge[];
	typeCounts: Map<string, number>;
	relationCounts: Map<string, number>;
};

export const idType = (id: string): string => id.split(':')[0] || 'unknown';

const idLabel = (id: string): string => (id.includes(':') ? id.slice(id.indexOf(':') + 1) : id);

/** The node of a userset (`role:<id>#assignee`), so that a role is one node however many grants name it. */
const nodeOf = (user: string): string => user.split('#')[0] ?? user;

/** Not drawn: the catalog's bookkeeping, the switch that no one holds, and `child`, which says `parent` once more. */
const NOT_DRAWN: ReadonlySet<string> = new Set([...BOOKKEEPING_RELATIONS, MANAGED_SWITCH, 'child']);

function edgeOf(tuple: TupleLike): GraphEdge {
	const source = nodeOf(tuple.user);
	const { relation, object } = tuple;
	const kind: EdgeKind = CONTAINED_BY.has(relation)
		? 'structural'
		: relation === 'assignee' || idType(source) === 'role'
			? 'membership'
			: 'grant';
	return {
		id: `${source}->${object}:${relation}`,
		source,
		target: object,
		label: kind === 'structural' ? 'holds' : relation === 'assignee' ? 'is in' : rungNoun(relation),
		kind,
		condition: tuple.condition?.name ?? null,
	};
}

/** The widest object first, and those of a kind by name. */
const byObject = (a: TupleLike, b: TupleLike): number =>
	kindRank(idType(a.object)) - kindRank(idType(b.object)) ||
	(a.name ?? a.object).localeCompare(b.name ?? b.object);

/** The grants among some tuples, and what holds what, around the node they were read from. */
export function grantGraph(tuples: readonly TupleLike[], start: string): BuiltGraph {
	const edges = [
		...new Map(
			tuples
				.filter((t) => !NOT_DRAWN.has(t.relation))
				.toSorted(byObject)
				.map(edgeOf)
				.map((edge) => [edge.id, edge]),
		).values(),
	];
	// The start is drawn even when no tuple names it.
	const ids = [...new Set([start, ...edges.flatMap((e) => [e.source, e.target])])];
	const nodes = ids.map((id): GraphNode => ({
		id,
		fgaType: idType(id),
		label: idLabel(id),
		role: id === start ? 'focus' : 'plain',
		via: null,
	}));
	return { nodes, edges, ...countFacets(nodes, edges) };
}

export function countFacets(
	nodes: readonly GraphNode[],
	edges: readonly GraphEdge[],
): Pick<BuiltGraph, 'typeCounts' | 'relationCounts'> {
	const count = (values: readonly string[]): Map<string, number> => {
		const counts = new Map<string, number>();
		for (const value of values) counts.set(value, (counts.get(value) ?? 0) + 1);
		return counts;
	};
	return {
		typeCounts: count(nodes.map((n) => n.fgaType)),
		relationCounts: count(edges.map((e) => e.label).filter((label) => label !== '')),
	};
}

export type Facets = { types: ReadonlySet<string>; relations: ReadonlySet<string> };

/** Narrow the graph to the facets picked. An empty set filters nothing, and the start always stays. */
export function applyFacets(graph: BuiltGraph, { types, relations }: Facets): BuiltGraph {
	if (types.size === 0 && relations.size === 0) return graph;
	const nodes = graph.nodes.filter(
		(n) => n.role === 'focus' || types.size === 0 || types.has(n.fgaType),
	);
	const present = new Set(nodes.map((n) => n.id));
	const edges = graph.edges.filter(
		(e) =>
			present.has(e.source) &&
			present.has(e.target) &&
			(relations.size === 0 || relations.has(e.label)),
	);
	// The unfiltered counts, so the rail shows what turning a facet back on would bring.
	return { nodes, edges, typeCounts: graph.typeCounts, relationCounts: graph.relationCounts };
}

/** A chip on the canvas, in pixels. */
export const CHIP = { width: 200, height: 46 };

/** The room of an edge's label, in pixels: one line of small text. */
const labelRoom = ({ label, condition }: GraphEdge) => ({
	width: label === '' ? 0 : label.length * 7 + (condition ? 24 : 8),
	height: label === '' ? 0 : 18,
});

export const place = ({ nodes, edges }: Pick<BuiltGraph, 'nodes' | 'edges'>): Arranged =>
	arrange(
		nodes.map(({ id }) => ({ id, ...CHIP })),
		edges.map((edge) => ({ ...edge, label: labelRoom(edge) })),
	);
