<script lang="ts" module>
	import type { EdgeTypes, NodeTypes } from '@xyflow/svelte';
	import LineageEdge from './LineageEdge.svelte';
	import LineageNode from './LineageNode.svelte';

	// Registered once at module scope, so a re-render never hands Svelte Flow new component types.
	const nodeTypes: NodeTypes = { lineage: LineageNode };
	const edgeTypes: EdgeTypes = { lineage: LineageEdge };
</script>

<script lang="ts">
	/**
	 * A table's Lineage tab (ADR 0231): what it was written from and what was written from it, drawn
	 * from the catalog's `upstream` and `downstream` doors at the depth the reader picks. Each door
	 * answers only the tables the reader may see; the tab draws exactly that, says when the door
	 * called its answer incomplete, and states a door's failure in one line as the page's other reads
	 * do, beside whatever the other door answered.
	 */
	import { MarkerType, type Edge } from '@xyflow/svelte';
	import { page } from '$app/state';
	import { scopeOf, tableHref } from '#lib/scope.ts';
	import { Button } from '@riksarkivet/ui/button';
	import { Select } from '@riksarkivet/ui/select';
	import { GraphCanvas } from '#lib/flow/index.ts';
	import type { ApiResult } from '#lib/api/client.ts';
	import {
		LINEAGE_MAX_DEPTH,
		lineageGraph,
		type LineageDirection,
		type LineageNodeType,
		type TableLineage,
	} from './lineage.ts';
	import { versionSearch } from './provenance.ts';
	import { fetchTableLineage } from './remote/catalog.api.ts';

	let { table }: { table: string } = $props();

	const DEPTHS = Array.from({ length: LINEAGE_MAX_DEPTH }, (_, i) => {
		const value = String(i + 1);
		return { value, label: value };
	});
	// The door's own default: the whole walk it will answer.
	let depthChoice = $state(String(LINEAGE_MAX_DEPTH));
	const depth = $derived(Number(depthChoice));

	const upRead = $derived(fetchTableLineage({ table, direction: 'upstream', depth }));
	const downRead = $derived(fetchTableLineage({ table, direction: 'downstream', depth }));
	const up = $derived(upRead.current);
	const down = $derived(downRead.current);
	const upstream = $derived(up?.ok ? up.data : null);
	const downstream = $derived(down?.ok ? down.data : null);

	// Each table is linked under this page's project; one in another project lands on its own page there.
	const scope = $derived(scopeOf(page.params));
	const hrefFor = (name: string): string => tableHref(scope, name, 'tab=lineage');
	// A step's label opens the commit that declared it, on the Versions tab of the table it wrote.
	const runHrefFor = (name: string, version: number, branch: string | null): string =>
		tableHref(scope, name, versionSearch(version, branch));
	const graph = $derived(lineageGraph(upstream, downstream, hrefFor, runHrefFor));

	// Writable deriveds: Svelte Flow writes its measurements back through the binding, and the next
	// answer replaces them.
	let nodes = $derived<LineageNodeType[]>(graph.nodes);
	let edges = $derived<Edge[]>(
		graph.edges.map((e) => ({ ...e, markerEnd: { type: MarkerType.ArrowClosed } })),
	);
	const fitTrigger = $derived(`${table}:${depth}:${graph.nodes.length}:${graph.edges.length}`);

	const incomplete = $derived(upstream?.complete === false || downstream?.complete === false);
	const drawn = $derived(graph.nodes.length > 1);
	const bothAnswered = $derived(upstream !== null && downstream !== null);

	const SIDES: { direction: LineageDirection; title: string }[] = [
		{ direction: 'upstream', title: 'Written from' },
		{ direction: 'downstream', title: 'Written into' },
	];

	function answerOf(direction: LineageDirection): ApiResult<TableLineage> | undefined {
		return direction === 'upstream' ? up : down;
	}

	function failure(result: ApiResult<TableLineage>): string {
		if (result.ok) return '';
		const why = result.status === 0 ? 'the catalog did not answer' : `HTTP ${result.status}`;
		return `could not be read (${why}): ${result.detail}`;
	}

	function readAgain(direction: LineageDirection): void {
		void fetchTableLineage({ table, direction, depth }).refresh();
	}
</script>

<section class="mb-5" aria-labelledby="lineage-heading" data-testid="table-lineage">
	<div class="mb-2 flex flex-wrap items-center justify-between gap-3">
		<h2
			id="lineage-heading"
			class="text-muted-foreground m-0 text-[13px] font-semibold tracking-wider uppercase"
		>
			Lineage
		</h2>
		<div class="text-muted-foreground flex items-center gap-2 text-xs">
			<span aria-hidden="true">Links to follow</span>
			<Select bind:value={depthChoice} ariaLabel="Links to follow" options={DEPTHS} />
		</div>
	</div>

	<dl class="mb-2 grid grid-cols-[max-content_1fr] gap-x-3 gap-y-1 text-xs">
		{#each SIDES as side (side.direction)}
			{@const result = answerOf(side.direction)}
			<dt class="text-muted-foreground">{side.title}</dt>
			<dd class="m-0" data-testid="lineage-{side.direction}">
				{#if result === undefined}
					Loading…
				{:else if !result.ok}
					<span class="text-destructive">{failure(result)}</span>
					<Button variant="ghost" size="xs" onclick={() => readAgain(side.direction)}
						>Read again</Button
					>
				{:else if result.data.tables.length === 0}
					no table that you can see
				{:else}
					{result.data.tables.length}
					{result.data.tables.length === 1 ? 'table' : 'tables'}
				{/if}
			</dd>
		{/each}
	</dl>

	{#if incomplete}
		<p class="text-xs" role="note" data-testid="lineage-incomplete">
			This picture is incomplete: the catalog left out tables you cannot see, or stopped at {depth}
			{depth === 1 ? 'link' : 'links'} or at 500 tables with more beyond.
		</p>
	{/if}

	{#if drawn}
		<div class="border-border bg-card mt-2 h-[440px] overflow-hidden rounded-sm border">
			<GraphCanvas
				bind:nodes
				bind:edges
				{nodeTypes}
				{edgeTypes}
				{fitTrigger}
				nodesDraggable={false}
				nodesConnectable={false}
			/>
		</div>
		<p class="text-muted-foreground mt-1.5 text-xs">
			Data flows left to right: the tables this one was written from on the left, those written from
			it on the right. Each step names the newest commit that declared it, and opens that commit's
			run. A dashed edge passes through a table you cannot see.
		</p>
	{:else if bothAnswered && !incomplete}
		<p class="text-muted-foreground text-xs" data-testid="lineage-empty">
			The catalog records no table this one was written from and none written from it.
		</p>
	{/if}
</section>
