/**
 * Layered layout for a directed graph: the console's one placer, which the access graphs and a
 * table's lineage lay out with.
 *
 * **Why not a force layout.** These graphs carry direction (subjects on the left, the resources they
 * reach on the right). A force simulation treats edges as springs and has no notion of direction, so
 * it settles into a blob and destroys the left-to-right reading. It is also non-deterministic (a
 * different arrangement every load, so no spatial memory) and animated (it visibly settles). d3-force
 * is the right tool for undirected, clustered graphs; these are not.
 *
 * **Why not dagre or ELK.** They are the correct family — Sugiyama layered layout — and would be
 * better than this at scale. They do not fit: `@dagrejs/dagre` unpacks to 1.1 MB and elkjs to 7.9 MB,
 * for graphs of tens of nodes, and the part a layered layout needs here is one phase of the
 * algorithm, not the whole library. If graphs grow past a few hundred nodes, dagre behind a dynamic
 * import is the upgrade — it also does proper coordinate assignment and routes long edges through
 * dummy nodes, which this deliberately does not.
 *
 * **What this does**, in the classic three phases:
 *
 *  1. **Partition.** Nodes with no edges at all are not part of the layered graph. They are placed in
 *     a compact grid below it instead of padding its first column.
 *  2. **Layer** by the caller's `depthOf`, its graph's own column for each node.
 *  3. **Order** within each layer by the barycentre of each node's neighbours in the previous layer,
 *     swept forward then backward a few times. This is Sugiyama's crossing-minimisation phase: without
 *     it nothing puts connected nodes near one another, and edges cross arbitrarily.
 */
/**
 * The minimum an edge must carry to be laid out. Declared structurally rather than importing
 * `GraphEdge`: this module only ever reads the two endpoints, and the JOBS plane synthesises its own
 * edges (job → producing-job) which have no `kind`. Demanding the full type would force a meaningless
 * field on a caller that has nothing to put in it.
 */
export interface LayoutEdge {
	source: string;
	target: string;
}

export interface Placed {
	x: number;
	y: number;
}

/** The default pitch: cards 200px wide and about 64px tall. */
const CARD_COL_W = 240;
const CARD_ROW_H = 110;
const X0 = 30;
const Y0 = 40;
/** Sweeps of the barycentre heuristic. Four is the usual point of diminishing returns. */
const SWEEPS = 4;

/**
 * The distance between columns and between rows. A graph whose edges carry labels widens its columns,
 * so a label sits between two cards rather than over them.
 */
interface Pitch {
	column?: number;
	row?: number;
}

/**
 * Positions for every node, keyed by id.
 *
 * Deterministic: the same graph always lays out identically, so a user's spatial memory survives a
 * poll. That is the property a force simulation cannot offer.
 */
export function layout(
	ids: string[],
	edges: readonly LayoutEdge[],
	depthOf: (id: string) => number,
	pitch: Pitch = {},
): Map<string, Placed> {
	const COL_W = pitch.column ?? CARD_COL_W;
	const ROW_H = pitch.row ?? CARD_ROW_H;
	const placed = new Map<string, Placed>();
	const degree = new Map<string, number>(ids.map((id) => [id, 0]));
	for (const e of edges) {
		if (e.source === e.target) continue;
		degree.set(e.source, (degree.get(e.source) ?? 0) + 1);
		degree.set(e.target, (degree.get(e.target) ?? 0) + 1);
	}

	// (1) PARTITION. An isolated node is not part of the layered graph and must not stretch its first
	// column.
	const connected = ids.filter((id) => (degree.get(id) ?? 0) > 0);
	const isolated = ids.filter((id) => (degree.get(id) ?? 0) === 0);

	// (2) LAYER.
	const layers: string[][] = [];
	for (const id of connected) {
		const d = depthOf(id);
		(layers[d] ??= []).push(id);
	}

	// Neighbours in the PREVIOUS layer, which is what a node's barycentre is measured against.
	const upstream = new Map<string, string[]>();
	const downstream = new Map<string, string[]>();
	for (const e of edges) {
		if (e.source === e.target) continue;
		(upstream.get(e.source) ?? upstream.set(e.source, []).get(e.source)!).push(e.target);
		(downstream.get(e.target) ?? downstream.set(e.target, []).get(e.target)!).push(e.source);
	}

	const rank = new Map<string, number>();
	for (const layer of layers) layer?.forEach((id, i) => rank.set(id, i));

	/** Mean rank of a node's neighbours in an adjacent layer; `null` when it has none there. */
	const barycentre = (id: string, side: Map<string, string[]>): number | null => {
		const ns = (side.get(id) ?? [])
			.map((n) => rank.get(n))
			.filter((r): r is number => r !== undefined);
		return ns.length === 0 ? null : ns.reduce((a, b) => a + b, 0) / ns.length;
	};

	// (3) ORDER. Sweep forward (order each layer by its upstream neighbours) then backward, repeatedly.
	// A node with no neighbour on the sweep's side keeps its current rank, so the sort stays stable.
	for (let s = 0; s < SWEEPS; s += 1) {
		const forward = s % 2 === 0;
		const indices = forward ? layers.keys() : [...layers.keys()].reverse();
		for (const d of indices) {
			const layer = layers[d];
			if (layer === undefined || layer.length < 2) continue;
			const side = forward ? upstream : downstream;
			const keyed = layer.map((id) => ({ id, b: barycentre(id, side) ?? rank.get(id) ?? 0 }));
			keyed.sort((a, b) => a.b - b.b);
			layers[d] = keyed.map((k) => k.id);
			layers[d]?.forEach((id, i) => rank.set(id, i));
		}
	}

	// Coordinates. Each layer is centred on the tallest one, so a wide fan-in does not sit against the
	// top edge while its single consumer floats in the middle of the next column.
	const tallest = layers.reduce((m, l) => Math.max(m, l?.length ?? 0), 0);
	layers.forEach((layer, d) => {
		if (layer === undefined) return;
		const offset = ((tallest - layer.length) / 2) * ROW_H;
		layer.forEach((id, i) => placed.set(id, { x: X0 + d * COL_W, y: Y0 + offset + i * ROW_H }));
	});

	// Isolated nodes: a compact grid BELOW the graph, roughly as wide as the graph is — but never
	// narrower than a square block. `layers.length` alone is 0 when the graph has NO edges at all,
	// which would collapse the grid to a single column, the tower this partition exists to prevent:
	// 60 nodes make one 6,600 px strip, and 120 fall outside the fitView gutters entirely.
	const isoCols = Math.max(1, layers.length, Math.ceil(Math.sqrt(isolated.length)));
	const graphBottom = Y0 + tallest * ROW_H + ROW_H;
	isolated.forEach((id, i) => {
		placed.set(id, {
			x: X0 + (i % isoCols) * COL_W,
			y: graphBottom + Math.floor(i / isoCols) * ROW_H,
		});
	});

	return placed;
}
