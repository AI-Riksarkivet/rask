/**
 * Places a directed graph in columns, left to right (Sugiyama's layered layout, without its coordinate phase).
 *
 * Within a column, nodes are ordered by the mean position of their neighbours, so that fewer edges cross. Nodes without
 * edges go in a grid below. It is written for tens of nodes: an edge over several columns may run behind a card.
 */
export interface LayoutEdge {
	source: string;
	target: string;
}

export interface Placed {
	x: number;
	y: number;
}

/** In pixels, for cards 200 wide and about 64 tall. */
const CARD_COL_W = 240;
const CARD_ROW_H = 110;
const X0 = 30;
const Y0 = 40;
/** How often the columns are reordered. */
const SWEEPS = 4;

/** Pixels from one column or row to the next. Widen the columns when the edges carry labels. */
interface Pitch {
	column?: number;
	row?: number;
}

/** Every node's position, by id; the same graph always gets the same ones. `depthOf` gives a node's column. */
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

	const connected = ids.filter((id) => (degree.get(id) ?? 0) > 0);
	const isolated = ids.filter((id) => (degree.get(id) ?? 0) === 0);

	const layers: string[][] = [];
	for (const id of connected) {
		const d = depthOf(id);
		(layers[d] ??= []).push(id);
	}

	const upstream = new Map<string, string[]>();
	const downstream = new Map<string, string[]>();
	for (const e of edges) {
		if (e.source === e.target) continue;
		(upstream.get(e.source) ?? upstream.set(e.source, []).get(e.source)!).push(e.target);
		(downstream.get(e.target) ?? downstream.set(e.target, []).get(e.target)!).push(e.source);
	}

	const rank = new Map<string, number>();
	for (const layer of layers) layer?.forEach((id, i) => rank.set(id, i));

	/** The mean rank of a node's neighbours on one side; `null` when it has none there. */
	const barycentre = (id: string, side: Map<string, string[]>): number | null => {
		const ns = (side.get(id) ?? [])
			.map((n) => rank.get(n))
			.filter((r): r is number => r !== undefined);
		return ns.length === 0 ? null : ns.reduce((a, b) => a + b, 0) / ns.length;
	};

	// Sweep forward and backward in turn. A node with no neighbour on the sweep's side keeps its rank.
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

	// Each column is centred on the tallest one.
	const tallest = layers.reduce((m, l) => Math.max(m, l?.length ?? 0), 0);
	layers.forEach((layer, d) => {
		if (layer === undefined) return;
		const offset = ((tallest - layer.length) / 2) * ROW_H;
		layer.forEach((id, i) => placed.set(id, { x: X0 + d * COL_W, y: Y0 + offset + i * ROW_H }));
	});

	// The grid of nodes without edges is as wide as the graph, or square when that is wider: a graph with no edges at all
	// has no columns.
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
