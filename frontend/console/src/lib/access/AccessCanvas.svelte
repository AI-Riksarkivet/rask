<script lang="ts" module>
	import type { EdgeTypes, NodeTypes } from '@xyflow/svelte';
	import AccessEdge, { type AccessEdgeType } from './AccessEdge.svelte';
	import AccessGraphNode, { type AccessNodeType } from './AccessGraphNode.svelte';

	// At module scope, because Svelte Flow needs the same objects on every render.
	const nodeTypes: NodeTypes = { access: AccessGraphNode };
	const edgeTypes: EdgeTypes = { access: AccessEdge };

	/** Below this zoom the names on the chips are too small to read, so a larger graph is moved around instead. */
	const READABLE = 0.9;
</script>

<script lang="ts">
	// Draws the access graph and its legend. The caller composes and filters the graph.
	import { Hourglass } from '@lucide/svelte';
	import { MarkerType } from '@xyflow/svelte';
	import { GraphCanvas, type Sized } from '#lib/flow/index.ts';
	import {
		CHIP,
		place,
		type BuiltGraph,
		type EdgeKind,
		type GraphEdge,
		type GraphNode,
	} from './graph';

	type Props = {
		graph: BuiltGraph;
		/** How a node is shown. */
		describe: (node: GraphNode) => {
			kind: string;
			name: string;
			note?: string | null;
			title: string | null;
		};
		/** The node that is open: it is marked and moved to, and a new object moves there again. */
		focus?: { id: string } | null;
		/** The node the graph is drawn around at first, and again when this changes. */
		around: string;
		/** Opens a node of the grants. Without it the graph is the model's, whose nodes open nothing. */
		onopen?: (id: string) => void;
	};

	let { graph, describe, focus = null, around, onopen }: Props = $props();

	// Hovering tints a node's edges, or the one edge. It dims nothing else: a fast exit over SVG loses the
	// leave event, which would leave the canvas dark.
	let hovered = $state<string | null>(null);
	let hoveredEdge = $state<string | null>(null);
	const touchedEdges = $derived(
		new Set(
			hoveredEdge !== null
				? [hoveredEdge]
				: graph.edges.filter((e) => e.source === hovered || e.target === hovered).map((e) => e.id),
		),
	);

	// Apart from the names, so that one that arrives late does not lay the graph out again.
	const placed = $derived(place(graph));

	// Svelte Flow writes a drag back through the binding, and the graph's next change replaces it.
	let nodes = $derived<Sized<AccessNodeType>[]>(
		graph.nodes.map((n) => ({
			id: n.id,
			type: 'access' as const,
			position: placed.nodes.get(n.id) ?? { x: 0, y: 0 },
			measured: CHIP,
			data: {
				note: null,
				...describe(n),
				role: n.role,
				opens: onopen !== undefined,
				open: n.id === focus?.id,
			},
		})),
	);

	const names = $derived(new Map(nodes.map(({ id, data }) => [id, data.name])));
	/** An edge as it is read out: `alice to admins: is in`. */
	function spoken({ source, target, label }: GraphEdge): string {
		const ends = [source, target].map((id) => names.get(id) ?? '').join(' to ');
		return label === '' ? ends : `${ends}: ${label}`;
	}

	const STROKE: Readonly<Record<EdgeKind, string>> = {
		grant: 'var(--success)',
		membership: 'var(--warning)',
		structural: 'var(--muted-foreground)',
	};
	// The colours are set here because `--xy-edge-stroke-selected` applies only to an edge the person
	// selected.
	function look(e: GraphEdge, touched: boolean): { color: string; style: string } {
		const color = touched || e.strong === true ? 'var(--primary)' : STROKE[e.kind];
		// Dashed is a grant that ends by itself.
		const dash = e.condition ? ' stroke-dasharray: 6 4;' : '';
		return { color, style: `stroke: ${color}; stroke-width: ${touched ? 2 : 1.5};${dash}` };
	}
	let edges = $derived<AccessEdgeType[]>(
		graph.edges.map((e) => {
			const { color, style } = look(e, touchedEdges.has(e.id));
			const route = placed.routes.get(e.id) ?? { points: [], label: { x: 0, y: 0 } };
			return {
				id: e.id,
				type: 'access' as const,
				source: e.source,
				target: e.target,
				ariaLabel: spoken(e),
				data: {
					label: e.label,
					timed: Boolean(e.condition) && e.kind !== 'structural',
					points: route.points,
					labelAt: route.label,
				},
				markerEnd: { type: MarkerType.ArrowClosed, width: 16, height: 16, color },
				style,
			};
		}),
	);
</script>

<!-- The hover is cleared here too, since a fast exit over SVG loses the element's own leave event. -->
<div
	role="presentation"
	class="relative min-w-0 flex-1 overflow-hidden rounded-lg border"
	onpointerleave={() => {
		hovered = null;
		hoveredEdge = null;
	}}
>
	<GraphCanvas
		bind:nodes
		bind:edges
		{nodeTypes}
		{edgeTypes}
		{focus}
		fitTrigger={around}
		fitAround={around}
		fitFloor={READABLE}
		nodesConnectable={false}
		nodesDraggable={false}
		onnodeclick={(e: { node: { id: string } }) => onopen?.(e.node.id)}
		onnodepointerenter={(e: { node: { id: string } }) => (hovered = e.node.id)}
		onnodepointerleave={() => (hovered = null)}
		onedgepointerenter={(e: { edge: { id: string } }) => (hoveredEdge = e.edge.id)}
		onedgepointerleave={() => (hoveredEdge = null)}
	/>
	<!-- Beside the zoom controls, because the corner on the right holds Svelte Flow's name. -->
	{#if onopen}
		<div
			class="text-muted-foreground bg-background/85 pointer-events-none absolute bottom-3.5 left-14 px-2 py-0.5 text-xs"
			data-slot="canvas-legend"
		>
			<span class="text-success">━</span> a person’s grant ·
			<span class="text-warning">━</span> a role’s, or being in one ·
			<span>━</span> holds · ┅ <Hourglass size={11} class="inline" aria-hidden="true" /> ends by itself
		</div>
	{/if}
</div>
