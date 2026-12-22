// Turns tuples and derivation trees into a laid-out graph, and decides what the current query highlights.

import type { ExpandNode } from '../access';
import { layout as placeLayered } from '#lib/flow/index.ts';

export const QUERY_KINDS = ['what', 'who', 'why'] as const;
export type QueryKind = (typeof QUERY_KINDS)[number];

/** The kind a URL's `?q=` names, or null when it names none. */
export function asQueryKind(raw: string | null): QueryKind | null {
	return (QUERY_KINDS as readonly string[]).includes(raw ?? '') ? (raw as QueryKind) : null;
}

/** Why a node is on screen: `focus` is the seed, `path` is on the derivation, `dim` is what the current query
 *  did not touch. */
export type NodeRole = 'focus' | 'path' | 'subject' | 'container' | 'dim';

export type GraphNode = {
	id: string;
	fgaType: string;
	label: string;
	role: NodeRole;
	/** Layout column: 0 is the focus, negative is towards the subject, positive towards the object, so every
	 *  arrow runs left to right. */
	depth: number;
	/** What put this node here, shown on the node. */
	via: string | null;
};

/** What an edge states: a grant somebody wrote, a role's membership, or a `parent` link. */
export type EdgeKind = 'grant' | 'membership' | 'structural';

export type GraphEdge = {
	id: string;
	source: string;
	target: string;
	label: string;
	onPath: boolean;
	/** Absent in the model view, which draws one colour. */
	kind?: EdgeKind;
	/** The condition of a time-boxed grant, drawn so that it does not look permanent. */
	condition?: string | null;
};

/** Splits a userset (`role:validators#assignee`), so a role is one node however many rungs name it. */
const subjectRef = (id: string): { node: string; rung: string | null } => {
	const hash = id.indexOf('#');
	return hash === -1 ? { node: id, rung: null } : { node: id.slice(0, hash), rung: id.slice(hash) };
};

const edgeKind = (subject: string, label: string): EdgeKind => {
	if (label === 'parent') return 'structural';
	const type = idType(subject);
	if (subject.includes('#') || type === 'role') return 'membership';
	return 'grant';
};

/** A stored tuple, or an edge made from a `list-objects` or `list-users` answer, which has no condition. */
export type TupleLike = {
	user: string;
	relation: string;
	object: string;
	condition?: { name: string } | null;
};

export type BuiltGraph = {
	nodes: GraphNode[];
	edges: GraphEdge[];
	typeCounts: Map<string, number>;
	relationCounts: Map<string, number>;
};

export const idType = (id: string): string => id.split(':')[0] || 'unknown';

const idLabel = (id: string): string => {
	const withoutType = id.includes(':') ? id.slice(id.indexOf(':') + 1) : id;
	return withoutType;
};

/** The types that stand on the left of a tuple as principals. */
const SUBJECT_TYPES = new Set(['user', 'role']);

export const isSubject = (id: string): boolean => SUBJECT_TYPES.has(idType(id));

/** The relation of a userset: `reader` for `table:db1$t#reader`. A bare relation is returned as it is. */
const relationOf = (userset: string): string => {
	const hash = userset.lastIndexOf('#');
	return hash === -1 ? userset : userset.slice(hash + 1) || userset;
};

/** How the model reached a hop. */
export type Mechanism = 'direct' | 'implied-by' | 'inherited-from' | 'excluded-by' | 'requires';

const MECHANISM_LABEL: Record<Mechanism, string> = {
	direct: 'granted directly',
	'implied-by': 'implied by',
	'inherited-from': 'inherited from',
	'excluded-by': 'EXCLUDED by',
	requires: 'also requires',
};

const mechanismLabel = (m: Mechanism): string => MECHANISM_LABEL[m];

type Walked = {
	nodes: Map<string, GraphNode>;
	edges: GraphEdge[];
};

/** Flatten a derivation tree into a graph. An `intersection` and a `difference` are kept as `requires` and
 *  `excluded-by`; without them a subject the model excludes would look granted. */
export function walkDerivation(
	tree: ExpandNode | null,
	rootObject: string,
	rootRelation: string,
): BuiltGraph {
	const acc: Walked = { nodes: new Map(), edges: [] };
	const rootId = rootObject;
	acc.nodes.set(rootId, {
		id: rootId,
		fgaType: idType(rootId),
		label: idLabel(rootId),
		role: 'focus',
		depth: 0,
		via: rootRelation,
	});
	if (tree) visit(tree, rootId, rootRelation, 0, 'direct', acc);
	return finish(acc);
}

function nodeFor(id: string, depth: number, via: string, acc: Walked): void {
	const existing = acc.nodes.get(id);
	if (existing) {
		// Depths run negative here, so the greater one is nearer the focus.
		if (depth > existing.depth) existing.depth = depth;
		return;
	}
	acc.nodes.set(id, {
		id,
		fgaType: idType(id),
		label: idLabel(id),
		// The facet filter never hides a `path` node.
		role: 'path',
		depth,
		via,
	});
}

function link(source: string, target: string, label: string, acc: Walked): void {
	const id = `${source}->${target}:${label}`;
	if (acc.edges.some((e) => e.id === id)) return;
	acc.edges.push({ id, source, target, label, onPath: true });
}

function visit(
	node: ExpandNode,
	anchor: string,
	relation: string,
	depth: number,
	mechanism: Mechanism,
	acc: Walked,
): void {
	for (const child of node.union ?? []) visit(child, anchor, relation, depth, mechanism, acc);
	for (const child of node.intersection ?? [])
		visit(child, anchor, relation, depth, 'requires', acc);
	if (node.difference) {
		if (node.difference.base) visit(node.difference.base, anchor, relation, depth, mechanism, acc);
		if (node.difference.subtract) {
			visit(node.difference.subtract, anchor, relation, depth, 'excluded-by', acc);
		}
	}

	const leaf = node.leaf;
	if (!leaf) return;

	// The grantees, a `user:*` wildcard included.
	for (const subject of leaf.users ?? []) {
		const ref = subjectRef(subject);
		nodeFor(ref.node, depth - 1, mechanismLabel(mechanism), acc);
		// The mechanism is on the node. On the edge it would widen the label, and Svelte Flow lets labels
		// overlap.
		link(ref.node, anchor, relation, acc);
	}

	// A rung on the same object: `reader` because the subject is `writer` here.
	if (leaf.computed) {
		// OpenFGA answers `computed` with its object: `table:bronze$pages#writer`.
		const rung = relationOf(leaf.computed);
		for (const child of leaf.expanded ?? []) {
			visit(child, anchor, rung, depth, 'implied-by', acc);
		}
	}

	// `X from Y`: the hop to the parent object.
	if (leaf.tuple_to_userset) {
		for (const child of leaf.expanded ?? []) {
			const childObject = (child.name ?? '').split('#')[0] ?? '';
			const childRelation = (child.name ?? '').split('#')[1] ?? relation;
			if (!childObject) continue;
			nodeFor(childObject, depth - 1, mechanismLabel('inherited-from'), acc);
			link(childObject, anchor, relation, acc);
			visit(child, childObject, childRelation, depth - 1, 'direct', acc);
		}
	}
}

function finish(acc: Walked): BuiltGraph {
	const nodes = [...acc.nodes.values()];
	return { nodes, edges: acc.edges, ...countFacets(nodes, acc.edges) };
}

/** Every tuple given as one graph with no focus. A node's column comes from its type: users, roles, then the
 *  hierarchy from project to table. */
export function buildWholeGraph(tuples: readonly TupleLike[]): BuiltGraph {
	const SUBJECT_DEPTH: Record<string, number> = { user: -2, role: -1 };
	const CONTAINER_DEPTH: Record<string, number> = {
		project: 0,
		warehouse: 1,
		namespace: 2,
		table: 3,
		materialized_view: 3,
		transaction: 3,
		model: 3,
	};
	const nodes = new Map<string, GraphNode>();
	const add = (id: string, rung: string | null = null) => {
		if (nodes.has(id)) return;
		const type = idType(id);
		nodes.set(id, {
			id,
			fgaType: type,
			label: idLabel(id),
			role: isSubject(id) ? 'subject' : 'container',
			depth: isSubject(id) ? (SUBJECT_DEPTH[type] ?? -1) : (CONTAINER_DEPTH[type] ?? 2),
			via: rung,
		});
	};
	const edges: GraphEdge[] = [];
	const seen = new Set<string>();
	for (const t of tuples) {
		const subject = subjectRef(t.user);
		add(subject.node, subject.rung);
		add(t.object);
		const id = `${subject.node}->${t.object}:${t.relation}`;
		if (seen.has(id)) continue;
		seen.add(id);
		edges.push({
			id,
			source: subject.node,
			target: t.object,
			label: t.relation,
			onPath: false,
			kind: edgeKind(t.user, t.relation),
			condition: t.condition?.name ?? null,
		});
	}
	const list = [...nodes.values()];
	return { nodes: list, edges, ...countFacets(list, edges) };
}

/** One hop of tuples around `seed`. */
export function buildNeighbourhood(seed: string, tuples: readonly TupleLike[]): BuiltGraph {
	const nodes = new Map<string, GraphNode>();
	nodes.set(seed, {
		id: seed,
		fgaType: idType(seed),
		label: idLabel(seed),
		role: 'focus',
		depth: 0,
		via: null,
	});
	const edges: GraphEdge[] = [];
	for (const t of tuples) {
		const subject = subjectRef(t.user);
		for (const [id, depth, rung] of [
			[subject.node, -1, subject.rung],
			[t.object, 1, null],
		] as const) {
			if (id === seed || nodes.has(id)) continue;
			nodes.set(id, {
				id,
				fgaType: idType(id),
				label: idLabel(id),
				role: isSubject(id) ? 'subject' : 'container',
				depth,
				via: rung,
			});
		}
		const id = `${subject.node}->${t.object}:${t.relation}`;
		if (!edges.some((e) => e.id === id)) {
			edges.push({
				id,
				source: subject.node,
				target: t.object,
				label: t.relation,
				onPath: false,
				kind: edgeKind(t.user, t.relation),
				condition: t.condition?.name ?? null,
			});
		}
	}
	const list = [...nodes.values()];
	return { nodes: list, edges, ...countFacets(list, edges) };
}

function countFacets(
	nodes: readonly GraphNode[],
	edges: readonly GraphEdge[],
): { typeCounts: Map<string, number>; relationCounts: Map<string, number> } {
	const typeCounts = new Map<string, number>();
	for (const n of nodes) typeCounts.set(n.fgaType, (typeCounts.get(n.fgaType) ?? 0) + 1);
	const relationCounts = new Map<string, number>();
	for (const e of edges) {
		const relation = e.label.split(' · ')[0] ?? e.label;
		relationCounts.set(relation, (relationCounts.get(relation) ?? 0) + 1);
	}
	return { typeCounts, relationCounts };
}

/** Lay a query's answer over the graph: a shared node takes the answer's role, and the rest is dimmed. */
export function overlay(base: BuiltGraph, answer: BuiltGraph | null): BuiltGraph {
	if (!answer) return base;
	const merged = new Map<string, GraphNode>();
	for (const n of base.nodes) merged.set(n.id, { ...n, role: 'dim' });
	// The answer's roles are kept. Marking its nodes `path` would stop the facets from narrowing them.
	for (const n of answer.nodes) merged.set(n.id, { ...n });
	const edges = new Map<string, GraphEdge>();
	for (const e of base.edges) edges.set(e.id, { ...e, onPath: false });
	for (const e of answer.edges) edges.set(e.id, { ...e, onPath: true });
	const nodes = [...merged.values()];
	const edgeList = [...edges.values()];
	return { nodes, edges: edgeList, ...countFacets(nodes, edgeList) };
}

export type Facets = { types: ReadonlySet<string>; relations: ReadonlySet<string> };

/** Narrow the graph to the facets picked. An empty set filters nothing, and a node on the derivation is never
 *  hidden. */
export function applyFacets(graph: BuiltGraph, facets: Facets): BuiltGraph {
	const { types, relations } = facets;
	if (types.size === 0 && relations.size === 0) return graph;

	const keepNode = (n: GraphNode) =>
		n.role === 'focus' || n.role === 'path' || types.size === 0 || types.has(n.fgaType);
	const nodes = graph.nodes.filter(keepNode);
	const present = new Set(nodes.map((n) => n.id));
	const edges = graph.edges.filter((e) => {
		if (!present.has(e.source) || !present.has(e.target)) return false;
		if (e.onPath || relations.size === 0) return true;
		return relations.has(e.label.split(' · ')[0] ?? e.label);
	});
	// The unfiltered counts, so the rail shows what turning a facet back on would bring.
	return { nodes, edges, typeCounts: graph.typeCounts, relationCounts: graph.relationCounts };
}

export type Positioned = GraphNode & { x: number; y: number };

/** Widen the placer's spacing, so an edge's label does not print over the node beside it. A larger stretch
 *  makes the graph wider than the canvas, and `fitView` then zooms out until the labels cannot be read. */
const COLUMN_STRETCH = 1.15;
const ROW_STRETCH = 1.1;

export function layout(
	nodes: readonly GraphNode[],
	edges: readonly GraphEdge[] = [],
): Positioned[] {
	if (nodes.length === 0) return [];
	// The placer indexes its layers by depth, so depths must start at 0. Ranking them also drops the empty
	// columns.
	const ranks = [...new Set(nodes.map((n) => n.depth))].sort((a, b) => a - b);
	const depthOf = new Map(nodes.map((n) => [n.id, ranks.indexOf(n.depth)]));
	const placed = placeLayered(
		nodes.map((n) => n.id),
		edges.map((e) => ({ source: e.source, target: e.target })),
		(id) => depthOf.get(id) ?? 0,
	);
	return nodes.map((n) => {
		const at = placed.get(n.id);
		return { ...n, x: (at?.x ?? 0) * COLUMN_STRETCH, y: (at?.y ?? 0) * ROW_STRETCH };
	});
}
