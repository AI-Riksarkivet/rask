<script lang="ts" module>
	import type { Node, NodeProps } from '@xyflow/svelte';

	export type HierarchyLevel = 'project' | 'warehouse' | 'namespace' | 'table';
	export type HierarchyData = {
		label: string;
		level: HierarchyLevel;
		detail?: string;
		/** Stands for the tables left out. */
		more?: boolean;
		/** Stands for a listing that could not be read. */
		err?: boolean;
		href?: string;
	};
	export type HierarchyNodeType = Node<HierarchyData, 'rung'>;
</script>

<script lang="ts">
	// One object in the project's hierarchy, a link when it has an `href`.
	import { Handle, Position } from '@xyflow/svelte';
	import { KIND_ICONS } from '#lib/kind-icons.ts';
	import { cn } from '@ui-kit/core/utils';
	import { capitalised } from '#lib/capitalised.ts';

	let { data }: NodeProps<HierarchyNodeType> = $props();

	const Tag = $derived(data.href ? 'a' : 'div');

	const Icon = $derived(KIND_ICONS[data.level]);

	const LEVEL_CLASS: Record<HierarchyLevel, string> = {
		project: 'border-primary bg-primary/10 ring-2 ring-primary/20',
		warehouse: 'border-success/60 bg-success/10',
		namespace: 'border-border bg-card',
		table: 'border-border/70 bg-muted/40',
	};
</script>

<svelte:element
	this={Tag}
	href={data.href}
	data-slot="hierarchy-node"
	role={data.href ? 'link' : undefined}
	class={cn(
		'flex w-52 items-center gap-2 rounded-lg border px-3 py-2 text-left',
		LEVEL_CLASS[data.level],
		data.more && 'border-dashed opacity-70',
		data.err && 'border-destructive text-destructive',
		data.href &&
			'no-underline transition-colors hover:border-primary hover:bg-primary/5 focus-visible:ring-ring focus-visible:ring-2 focus-visible:outline-none',
	)}
>
	<Icon class="text-muted-foreground size-4 shrink-0" aria-hidden="true" />
	<div class="min-w-0 leading-tight">
		<div class="text-muted-foreground text-xs">{capitalised(data.level)}</div>
		<div data-slot="hierarchy-node-name" class="truncate text-sm" title={data.label}>
			{data.label}
		</div>
		{#if data.detail}<div class="text-muted-foreground truncate text-xs">{data.detail}</div>{/if}
	</div>
	<Handle
		type="target"
		position={Position.Left}
		class="size-0! min-h-0! min-w-0! border-0! opacity-0!"
	/>
	<Handle
		type="source"
		position={Position.Right}
		class="size-0! min-h-0! min-w-0! border-0! opacity-0!"
	/>
</svelte:element>
