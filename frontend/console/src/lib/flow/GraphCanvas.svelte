<script lang="ts">
	// A graph drawn with Svelte Flow, with zoom controls. It fills its parent, which must have a height, or nothing shows.
	// Declare `nodeTypes` and `edgeTypes` once, because Svelte Flow needs the same object on every render.
	import { Background, BackgroundVariant, Controls, MiniMap, SvelteFlow } from '@xyflow/svelte';
	import type { Edge, EdgeTypes, FitViewOptions, Node, NodeTypes } from '@xyflow/svelte';
	import type { Snippet } from 'svelte';
	import FlowAutoFit from './FlowAutoFit.svelte';
	import FlowFocus from './FlowFocus.svelte';
	import { appearance } from '@ui-kit/core/appearance';

	type Props = {
		nodes: Node[];
		edges: Edge[];
		nodeTypes?: NodeTypes;
		edgeTypes?: EdgeTypes;
		/** The graph is fitted again when this changes, so make it from the nodes' ids. Undefined turns fitting off. */
		fitTrigger?: string | undefined;
		fitPadding?: FitViewOptions['padding'];
		fitMaxZoom?: number;
		/** The smallest zoom used to fit the height; a taller graph is drawn from its top. Needs `fitTrigger`. */
		fitFloor?: number | undefined;
		/** Moves the viewport to one node. Pass a new object to move to the same node again. */
		focus?: { id: string } | null;
		minimap?: boolean;
		backgroundGap?: number;
		/** Drawn over the canvas; its parts must position themselves. */
		overlay?: Snippet;
	};

	let {
		nodes = $bindable(),
		edges = $bindable(),
		nodeTypes,
		edgeTypes,
		fitTrigger,
		fitPadding = 0.22,
		fitMaxZoom = 1,
		fitFloor = undefined,
		focus = null,
		minimap = false,
		backgroundGap = 16,
		overlay,
		...rest
	}: Props & Record<string, unknown> = $props();

	// Svelte Flow puts the mode on its root as a class, `light` when none is given, and the design system's light colours
	// follow that class even on a dark page.
	const colorMode = $derived(appearance.dark ? 'dark' : 'light');
</script>

<div class="relative h-full w-full" data-slot="graph-canvas">
	<!-- With `fitFloor`, `FlowAutoFit` makes the first fit, so Svelte Flow's own is off. -->
	<SvelteFlow
		bind:nodes
		bind:edges
		{nodeTypes}
		{edgeTypes}
		{colorMode}
		fitView={fitFloor === undefined}
		{...rest}
	>
		<Background variant={BackgroundVariant.Dots} gap={backgroundGap} />
		<Controls />
		{#if minimap}<MiniMap />{/if}
		{#if fitTrigger !== undefined}
			<FlowAutoFit
				trigger={fitTrigger}
				padding={fitPadding}
				maxZoom={fitMaxZoom}
				floor={fitFloor}
			/>
		{/if}
		<FlowFocus target={focus} padding={fitPadding} />
	</SvelteFlow>
	{@render overlay?.()}
</div>
