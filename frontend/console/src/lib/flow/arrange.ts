/** Places a directed graph in columns, left to right. Each edge label gets room of its own, and an edge over several
 *  columns goes around the nodes between. */
import {
	Graph,
	layout,
	type EdgeLabel,
	type GraphLabel,
	type NodeLabel,
	type Point,
} from '@dagrejs/dagre';

export type { Point };

type Size = { width: number; height: number };

/** The points an edge goes through, from the side of the node it leaves to the side it enters, and its label's middle. */
export type Route = { points: Point[]; label: Point };

export type Arranged = {
	/** The top left corner of each node, by id. */
	nodes: Map<string, Point>;
	/** By the edge's id. */
	routes: Map<string, Route>;
};

/** Pixels between two nodes of a column, and from a node to the label of its edge. */
const BETWEEN_ROWS = 14;
const BESIDE_LABEL = 26;

/** Nodes of one column that no edge orders keep the order they are given in. */
export function arrange(
	nodes: readonly ({ id: string } & Size)[],
	edges: readonly { id: string; source: string; target: string; label: Size }[],
): Arranged {
	const graph = new Graph<GraphLabel, NodeLabel, EdgeLabel>({ multigraph: true });
	graph.setGraph({
		rankdir: 'LR',
		nodesep: BETWEEN_ROWS,
		edgesep: BETWEEN_ROWS / 2,
		// A label stands in a column of its own, halfway.
		ranksep: 2 * BESIDE_LABEL,
	});
	for (const { id, width, height } of nodes) graph.setNode(id, { width, height });
	for (const { id, source, target, label } of edges)
		graph.setEdge(source, target, { ...label, labelpos: 'c' }, id);
	layout(graph);

	// dagre may turn a column upside down where no edge decides, and the mirrored graph crosses no more edges.
	const middles = nodes.map(({ id }) => graph.node(id));
	let inOrder = 0;
	for (const [i, one] of middles.entries())
		for (const other of middles.slice(i + 1))
			if (one.x === other.x) inOrder += Math.sign((other.y ?? 0) - (one.y ?? 0));
	const bottom = graph.graph().height ?? 0;
	const upright = <P extends Point>(at: P): P => (inOrder < 0 ? { ...at, y: bottom - at.y } : at);

	const box = (id: string): Point & Size => {
		const { x = 0, y = 0, width = 0, height = 0 } = graph.node(id);
		const middle = upright({ x, y });
		return { x: middle.x - width / 2, y: middle.y - height / 2, width, height };
	};

	return {
		nodes: new Map(
			nodes.map(({ id }) => {
				const { x, y } = box(id);
				return [id, { x, y }];
			}),
		),
		routes: new Map(
			edges.map(({ id, source, target }) => {
				const { points = [], x = 0, y = 0 } = graph.edge(source, target, id);
				const label = upright({ x, y });
				const from = box(source);
				const to = box(target);
				// In a ring one edge runs right to left. It goes between the sides that face each other, and meets them
				// apart from the edges that run the other way.
				const back = to.x < from.x;
				const meets = (at: Point & Size, side: 'left' | 'right'): Point => {
					const above = label.y <= at.y + at.height / 2;
					const down = back ? (above ? 1 / 4 : 3 / 4) : 1 / 2;
					return { x: at.x + (side === 'right' ? at.width : 0), y: at.y + at.height * down };
				};
				return [
					id,
					{
						// dagre's own first and last point can lie on a node's top.
						points: [
							meets(from, back ? 'left' : 'right'),
							...points.slice(1, -1).map(upright),
							meets(to, back ? 'right' : 'left'),
						],
						label,
					},
				];
			}),
		),
	};
}

/** An SVG path through some points that is level at each of them. */
export function levelCurve([start, ...rest]: readonly Point[]): string {
	if (start === undefined) return '';
	let at = start;
	let path = `M ${at.x},${at.y}`;
	for (const next of rest) {
		const half = (at.x + next.x) / 2;
		path += ` C ${half},${at.y} ${half},${next.y} ${next.x},${next.y}`;
		at = next;
	}
	return path;
}
