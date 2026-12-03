<script lang="ts">
	// One table on a table's lineage graph: its path, a link to its page while it stands, and the two
	// marks the catalog's answer carries, a table that no longer stands and one reached only through a
	// table the reader may not see. Data flows left to right, so it takes edges on its left and sends
	// them from its right.
	import { Handle, Position, type NodeProps } from '@xyflow/svelte';
	import { Database } from '@lucide/svelte';
	import { cn } from '@riksarkivet/ui/utils';
	import { DELIMITER } from '#lib/api/identifiers.ts';
	import { catalogPath } from '#lib/catalog-trail.ts';
	import type { LineageNodeType } from './lineage.ts';

	let { data }: NodeProps<LineageNodeType> = $props();

	const Tag = $derived(data.href ? 'a' : 'div');
	const path = $derived(catalogPath(data.name));
	// A card is narrow and sibling tables share their warehouse and namespace, so the table's own
	// name leads and the path it lives under follows; the whole path is the card's accessible name.
	const leaf = $derived(data.name.slice(data.name.lastIndexOf(DELIMITER) + 1));
	const parent = $derived(
		data.name.includes(DELIMITER)
			? catalogPath(data.name.slice(0, data.name.lastIndexOf(DELIMITER)))
			: null,
	);
	const note = $derived(
		data.focus
			? 'this table'
			: !data.standing
				? 'no longer stands'
				: data.viaHidden
					? 'through a table you cannot see'
					: null,
	);
</script>

<svelte:element
	this={Tag}
	href={data.href}
	data-slot="lineage-node"
	data-focus={data.focus || undefined}
	class={cn(
		'flex w-[200px] items-center gap-2 rounded-lg border px-3 py-2 text-left shadow-sm',
		data.focus ? 'border-primary bg-primary/10 ring-primary/20 ring-2' : 'border-border bg-card',
		!data.standing && 'border-dashed opacity-70',
		data.viaHidden && 'border-dashed',
		data.href &&
			'hover:border-primary hover:bg-primary/5 focus-visible:ring-ring no-underline transition-colors focus-visible:ring-2 focus-visible:outline-none',
	)}
>
	<Database class="text-muted-foreground size-4 shrink-0" aria-hidden="true" />
	<div class="min-w-0 leading-tight">
		<span class="sr-only">{path}</span>
		<div class="truncate text-sm font-medium" title={path} aria-hidden="true">{leaf}</div>
		{#if parent}
			<div class="text-muted-foreground truncate text-xs" aria-hidden="true">{parent}</div>
		{/if}
		{#if note}<div class="text-muted-foreground text-xs">{note}</div>{/if}
	</div>
	<Handle type="target" position={Position.Left} class="!opacity-0" />
	<Handle type="source" position={Position.Right} class="!opacity-0" />
</svelte:element>
