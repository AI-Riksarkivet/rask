<script lang="ts">
	// One step of a table's lineage: the link from the table read to the table written, labelled with
	// the newest commit that declared it (its job or operation, the version it wrote, its run and its
	// time and its author), which opens that commit's run on the Versions tab of the table it
	// wrote. A broken edge stands for a path through at least one table the reader
	// may not see, and says only that.
	import { BaseEdge, EdgeLabel, getBezierPath, type EdgeProps } from '@xyflow/svelte';
	import { formatZoned } from '@riksarkivet/ui/utils';
	import type { LineageEdgeType } from './lineage.ts';

	let {
		id,
		sourceX,
		sourceY,
		targetX,
		targetY,
		sourcePosition,
		targetPosition,
		markerEnd,
		data,
	}: EdgeProps<LineageEdgeType> = $props();

	const geometry = $derived(
		getBezierPath({ sourceX, sourceY, targetX, targetY, sourcePosition, targetPosition }),
	);
	const broken = $derived(data?.broken === true);
</script>

<BaseEdge
	{id}
	path={geometry[0]}
	{markerEnd}
	style={broken ? 'stroke-dasharray: 6 5;' : undefined}
/>
<EdgeLabel x={geometry[1]} y={geometry[2]} class="nopan">
	<svelte:element
		this={data?.runHref ? 'a' : 'div'}
		href={data?.runHref ?? undefined}
		data-slot="lineage-step"
		class={[
			'bg-card text-muted-foreground block max-w-[160px] rounded border px-1.5 py-0.5 text-[0.6875rem] leading-tight no-underline',
			data?.runHref &&
				'hover:border-primary hover:bg-primary/5 focus-visible:ring-ring transition-colors focus-visible:ring-2 focus-visible:outline-none',
		]}
	>
		{#if broken}
			<div>through a table you cannot see</div>
		{:else if data?.clone}
			<div class="text-foreground">clone</div>
		{:else if data}
			<div class="text-foreground truncate">
				{data.step ?? 'commit'}{data.version !== null ? ` · v${data.version}` : ''}{data.branch
					? ` @ ${data.branch}`
					: ''}
			</div>
			{#if data.run}<div class="truncate font-mono" title={data.run}>run {data.run}</div>{/if}
			{#if data.at}<div class="tabular-nums">{formatZoned(data.at)}</div>{/if}
			{#if data.author}<div class="truncate" title={data.author}>by {data.author}</div>{/if}
		{/if}
	</svelte:element>
</EdgeLabel>
