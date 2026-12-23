<script lang="ts" module>
	import type { Node, NodeProps } from '@xyflow/svelte';

	export type LineageNodeData = {
		kind: 'table' | 'job';
		name: string;
		/** Said beside the kind. */
		note: string | null;
		title: string;
		/** Pixels. */
		width: number;
		/** The page's own table. */
		own: boolean;
		/** For a table that is gone, and for a job that was not named. */
		dashed: boolean;
		href: string | null;
	};
	export type LineageNodeType = Node<LineageNodeData, 'lineage'>;

	/** Pixels. */
	export const CHIP_HEIGHT = 46;
</script>

<script lang="ts">
	// A table on the lineage graph, or the job that wrote one from others.
	import { Handle, Position } from '@xyflow/svelte';
	import Link from '#lib/Link.svelte';
	import ObjectChip from '#lib/ObjectChip.svelte';

	let { data }: NodeProps<LineageNodeType> = $props();
</script>

{#snippet chip()}
	<ObjectChip
		kind={data.kind}
		name={data.name}
		note={data.note}
		title={data.title}
		strong={data.own}
		oneLine
		class={[
			'h-full',
			{
				'border-dashed': data.dashed,
				'hover:border-primary hover:bg-primary/5 transition-colors': data.href !== null,
			},
		]}
	/>
{/snippet}

<!-- The chip lets the canvas shine through, so it stands on a ground of its own. -->
<div
	class="bg-background rounded-lg text-sm"
	style:width="{data.width}px"
	style:height="{CHIP_HEIGHT}px"
	data-slot="lineage-{data.kind}"
>
	<!-- Svelte Flow draws an edge only between two handles. Where it runs is the layout's, so they are neither shown nor
	     read out. -->
	<Handle
		type="target"
		position={Position.Left}
		isConnectable={false}
		class="opacity-0"
		aria-hidden="true"
	/>
	{#if data.href !== null}
		<Link
			href={data.href}
			class="focus-visible:ring-ring block h-full rounded-lg no-underline outline-none focus-visible:ring-2"
		>
			{@render chip()}
		</Link>
	{:else}
		{@render chip()}
	{/if}
	<Handle
		type="source"
		position={Position.Right}
		isConnectable={false}
		class="opacity-0"
		aria-hidden="true"
	/>
</div>
