<script lang="ts" module>
	import type { Edge } from '@xyflow/svelte';
	import type { Point } from '#lib/flow/index.ts';

	export type AccessEdgeData = {
		label: string;
		/** Whether the grant ends by itself. */
		timed: boolean;
		/** Where it runs, its two ends included. */
		points: Point[];
		labelAt: Point;
	};
	export type AccessEdgeType = Edge<AccessEdgeData, 'access'>;
</script>

<script lang="ts">
	// One edge of the access graph, with its label in the room the layout kept for it.
	import { Hourglass } from '@lucide/svelte';
	import { BaseEdge, EdgeLabel, type EdgeProps } from '@xyflow/svelte';
	import { levelCurve } from '#lib/flow/index.ts';

	let { id, markerEnd, style, data }: EdgeProps<AccessEdgeType> = $props();

	const path = $derived(levelCurve(data?.points ?? []));
</script>

<BaseEdge {id} {path} {markerEnd} {style} />
{#if data && data.label !== ''}
	<EdgeLabel x={data.labelAt.x} y={data.labelAt.y} class="pointer-events-none" transparent>
		<span
			class="bg-background text-foreground flex items-center gap-1 px-1 text-xs leading-tight whitespace-nowrap"
			data-slot="access-edge"
		>
			{data.label}
			{#if data.timed}<Hourglass size={11} aria-label="ends by itself" />{/if}
		</span>
	</EdgeLabel>
{/if}
