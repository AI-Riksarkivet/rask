<script lang="ts" module>
	import type { Node, NodeProps } from '@xyflow/svelte';
	import type { NodeRole } from './graph';

	export type AccessData = {
		kind: string;
		name: string;
		/** Said beside the kind: what holds the object. */
		note: string | null;
		/** The whole name, or what the model says of a relation. */
		title: string | null;
		role: NodeRole;
		/** Whether a click opens something. */
		opens: boolean;
		/** Whether it is the one open. */
		open: boolean;
	};
	export type AccessNodeType = Node<AccessData, 'access'>;
</script>

<script lang="ts">
	// One node of the access graph.
	import { Handle, Position } from '@xyflow/svelte';
	import { CHIP } from './graph.ts';
	import ObjectChip from '#lib/ObjectChip.svelte';

	let { data }: NodeProps<AccessNodeType> = $props();
</script>

{#snippet chip()}
	<ObjectChip
		kind={data.kind}
		name={data.name}
		note={data.note}
		title={data.title}
		strong={data.role === 'focus'}
		oneLine
	/>
{/snippet}

<!-- The chip lets the canvas shine through, so it stands on a ground of its own. -->
<div
	class={[
		'bg-background rounded-lg text-sm',
		{ 'opacity-60': data.role === 'dim', 'ring-primary ring-2': data.open },
	]}
	style:width="{CHIP.width}px"
	data-slot="access-node"
	data-role={data.role}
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
	{#if data.opens}
		<!-- Its click reaches the canvas, which opens the node. -->
		<button
			type="button"
			class="focus-visible:ring-ring block w-full cursor-pointer rounded-lg text-left outline-none focus-visible:ring-2 focus-visible:ring-offset-2"
		>
			{@render chip()}
		</button>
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
