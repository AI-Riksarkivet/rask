<script lang="ts" module>
	import type { Edge } from '@xyflow/svelte';
	import type { Point } from '#lib/flow/index.ts';

	export type LineageEdgeData = {
		/** Empty where the arrow says nothing. */
		label: string;
		title: string | null;
		/** The page that the label opens, and its name for one who does not see where the arrow points. */
		href: string | null;
		opens: string | null;
		/** Where it runs, its two ends included. */
		points: Point[];
		/** Whether the graph runs from the top down. */
		down: boolean;
		labelAt: Point;
	};
	export type LineageEdgeType = Edge<LineageEdgeData, 'lineage'>;
</script>

<script lang="ts">
	// An arrow of the lineage graph, with the version it made of a table where a job wrote one.
	import { BaseEdge, EdgeLabel, type EdgeProps } from '@xyflow/svelte';
	import { levelCurve } from '#lib/flow/index.ts';
	import Link from '#lib/Link.svelte';

	let { id, markerEnd, style, data }: EdgeProps<LineageEdgeType> = $props();

	const path = $derived(levelCurve(data?.points ?? [], data?.down));
</script>

<BaseEdge {id} {path} {markerEnd} {style} />
{#if data && data.label !== ''}
	<EdgeLabel x={data.labelAt.x} y={data.labelAt.y} class="nopan" transparent>
		{#if data.href !== null}
			<Link
				href={data.href}
				title={data.title}
				aria-label={data.opens}
				class="bg-card text-foreground hover:border-primary focus-visible:ring-ring flex h-6 items-center rounded-sm border px-1.5 text-xs whitespace-nowrap tabular-nums no-underline outline-none focus-visible:ring-2"
				>{data.label}</Link
			>
		{:else}
			<span
				class="bg-background text-muted-foreground flex h-6 items-center px-1 text-xs whitespace-nowrap tabular-nums"
				title={data.title}>{data.label}</span
			>
		{/if}
	</EdgeLabel>
{/if}
