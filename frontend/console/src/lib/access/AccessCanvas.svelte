<script lang="ts" module>
	import AccessGraphNode, { type AccessNodeType } from './AccessGraphNode.svelte';
	import type { NodeTypes } from '@xyflow/svelte';

	// At module scope, because Svelte Flow needs the same object on every render.
	const nodeTypes: NodeTypes = { access: AccessGraphNode };
</script>

<script lang="ts">
	// Draws the access graph and its legend. The caller composes and filters the graph.
	import { type Edge, MarkerType } from '@xyflow/svelte';
	import { Badge } from '@ui-kit/core/badge';
	import * as Empty from '@ui-kit/core/empty';
	import { GraphCanvas } from '#lib/flow/index.ts';
	import { type BuiltGraph, layout } from './graph';

	type Props = {
		graph: BuiltGraph;
		/** The number of nodes before the filter; 0 shows the empty state. */
		total: number;
		/** The current name of each table and namespace, by its uuid id. */
		names: ReadonlyMap<string, string>;
		/** The node to centre on; a new object centres again. */
		focus: { id: string } | null;
		/** The graph is fitted to the canvas again when this changes. */
		fitTrigger: string;
		/** The number of hops a query lit, or `null` when no query answered. */
		litHops: number | null;
		onnodeclick: (event: { node: { id: string } }) => void;
	};

	let { graph, total, names, focus, fitTrigger, litHops, onnodeclick }: Props = $props();

	// Hovering tints a node's edges, or the one edge. It dims nothing else: a fast exit over SVG loses the
	// leave event, which would leave the canvas dark.
	let hovered = $state<string | null>(null);
	let hoveredEdge = $state<string | null>(null);
	const touchedEdges = $derived.by(() => {
		if (hoveredEdge) return new Set([hoveredEdge]);
		if (!hovered) return null;
		const edgeIds = new Set<string>();
		for (const e of graph.edges) {
			if (e.source === hovered || e.target === hovered) edgeIds.add(e.id);
		}
		return edgeIds;
	});

	// Apart from `edges`, so that moving the pointer does not lay the graph out again.
	const positioned = $derived(layout(graph.nodes, graph.edges));

	// Svelte Flow writes a drag back through the binding, and the graph's next change replaces it.
	let nodes = $derived<AccessNodeType[]>(
		positioned.map((n) => ({
			id: n.id,
			type: 'access' as const,
			position: { x: n.x, y: n.y },
			data: {
				fgaId: n.id,
				fgaType: n.fgaType,
				label: names.get(n.id) ?? n.label,
				role: n.role,
				via: n.via,
			},
		})),
	);

	// The colours are set here because `--xy-edge-stroke-selected` applies only to an edge the person
	// selected.
	let edges = $derived<Edge[]>(
		graph.edges.map((e) => ({
			id: e.id,
			source: e.source,
			target: e.target,
			label: e.condition ? `${e.label} ⏳` : e.label,
			animated: e.onPath,
			markerEnd: {
				type: MarkerType.ArrowClosed,
				width: 18,
				height: 18,
				color: e.onPath ? 'var(--primary)' : restingStroke(e.kind),
			},
			style: edgeStyle(e, touchedEdges?.has(e.id) ?? false),
		})),
	);

	const KIND_STROKE: Record<string, string> = {
		grant: 'var(--success)',
		membership: 'var(--warning)',
		structural: 'var(--muted-foreground)',
	};
	function restingStroke(kind: string | undefined): string {
		return KIND_STROKE[kind ?? 'structural'] ?? 'var(--muted-foreground)';
	}

	function edgeStyle(
		e: { onPath: boolean; kind?: string; condition?: string | null },
		touched: boolean,
	): string {
		// Dashed is a time-boxed grant.
		const dash = e.condition ? ' stroke-dasharray: 6 4;' : '';
		if (e.onPath) return `stroke: var(--primary); stroke-width: 2;${dash}`;
		if (touched) return `stroke: var(--primary); stroke-width: 1.75; opacity: 0.75;${dash}`;
		const faint = e.kind === 'structural' || e.kind === undefined ? 0.35 : 0.5;
		return `stroke: ${restingStroke(e.kind)}; opacity: ${faint};${dash}`;
	}
</script>

<!-- The hover is cleared here too, since a fast exit over SVG loses the element's own leave event. -->
<div
	role="presentation"
	class="relative min-w-0 flex-1 overflow-hidden max-sm:h-96 max-sm:flex-none rounded-md border border-border"
	onpointerleave={() => {
		hovered = null;
		hoveredEdge = null;
	}}
>
	{#if total === 0}
		<Empty.Root class="h-full">
			<Empty.Description
				>Ask a question above to put the live graph on the canvas.</Empty.Description
			>
		</Empty.Root>
	{:else}
		<GraphCanvas
			bind:nodes
			bind:edges
			{nodeTypes}
			{focus}
			{fitTrigger}
			fitPadding={0.2}
			fitMaxZoom={1.25}
			{onnodeclick}
			onnodepointerenter={(e: { node: { id: string } }) => (hovered = e.node.id)}
			onnodepointerleave={() => (hovered = null)}
			onedgepointerenter={(e: { edge: { id: string } }) => (hoveredEdge = e.edge.id)}
			onedgepointerleave={() => (hoveredEdge = null)}
		/>
	{/if}
	{#if litHops !== null}
		<Badge variant="secondary" class="absolute top-2 right-2 font-mono">
			{litHops} hop{litHops === 1 ? '' : 's'} lit
		</Badge>
	{/if}
	<!-- Bottom right, because Svelte Flow's controls stand bottom left. -->
	{#if total > 0}
		<div
			class="pointer-events-none absolute right-2 bottom-2 rounded max-sm:left-14 bg-background/80 px-2 py-0.5 text-[0.6875rem] text-muted-foreground"
			data-slot="canvas-legend"
		>
			<span class="text-primary">━</span> derivation path ·
			<span class="text-success">━</span> grant ·
			<span class="text-warning">━</span> role ·
			<span>─</span> parent ·
			<span>┅ ⏳</span> time-boxed ·
			<span class="opacity-50">▢</span> dimmed = filtered out or off-query
		</div>
	{/if}
</div>
