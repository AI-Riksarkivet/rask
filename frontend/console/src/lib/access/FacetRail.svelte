<script lang="ts">
	// The access graph's filter, by type and by permission. The counts must be those of the unfiltered graph,
	// so a facet that is off shows what it would bring back.
	import { Button } from '@ui-kit/core/button';
	import { Checkbox } from '@ui-kit/core/checkbox';
	import * as Empty from '@ui-kit/core/empty';
	import { Filter, RotateCcw } from '@lucide/svelte';

	type Props = {
		typeCounts: ReadonlyMap<string, number>;
		relationCounts: ReadonlyMap<string, number>;
		selectedTypes: Set<string>;
		selectedRelations: Set<string>;
		shown: number;
		total: number;
		onchange: (next: { types: Set<string>; relations: Set<string> }) => void;
	};

	let {
		typeCounts,
		relationCounts,
		selectedTypes,
		selectedRelations,
		shown,
		total,
		onchange,
	}: Props = $props();

	const types = $derived([...typeCounts.entries()].toSorted((a, b) => a[0].localeCompare(b[0])));
	const relations = $derived(
		[...relationCounts.entries()].toSorted((a, b) => b[1] - a[1] || a[0].localeCompare(b[0])),
	);
	const filtering = $derived(selectedTypes.size > 0 || selectedRelations.size > 0);

	// Returns a new Set: `$state` does not see a change made inside one.
	function toggle(set: Set<string>, key: string): Set<string> {
		const next = new Set(set);
		if (next.has(key)) next.delete(key);
		else next.add(key);
		return next;
	}
</script>

<div class="flex max-h-96 flex-col gap-4 overflow-y-auto" data-slot="facet-rail">
	<div class="flex items-center gap-1.5 text-[0.6875rem] tracking-wider uppercase">
		<Filter size={12} /> Filter
	</div>

	<section class="flex flex-col gap-1">
		<h3 class="text-muted-foreground text-[0.6875rem] tracking-wider uppercase">Type</h3>
		<!-- Do not wrap the checkbox in the <label>: Bits UI renders it as a <button>, and the label would
		     send each click to it a second time. -->
		{#each types as [type, count] (type)}
			<div class="flex items-center gap-2 py-0.5 text-[0.8125rem]">
				<Checkbox
					id="facet-type-{type}"
					checked={selectedTypes.has(type)}
					onCheckedChange={() =>
						onchange({ types: toggle(selectedTypes, type), relations: selectedRelations })}
					aria-label="Filter by type {type}"
				/>
				<label for="facet-type-{type}" class="flex-1 cursor-pointer truncate font-mono"
					>{type}</label
				>
				<span class="tabular-nums text-muted-foreground">{count}</span>
			</div>
		{:else}
			<Empty.Root size="sm" align="start" class="py-1">
				<Empty.Description>Nothing on the canvas yet.</Empty.Description>
			</Empty.Root>
		{/each}
	</section>

	<section class="flex flex-col gap-1">
		<h3 class="text-muted-foreground text-[0.6875rem] tracking-wider uppercase">Permission</h3>
		{#each relations as [relation, count] (relation)}
			<div class="flex items-center gap-2 py-0.5 text-[0.8125rem]">
				<Checkbox
					id="facet-relation-{relation}"
					checked={selectedRelations.has(relation)}
					onCheckedChange={() =>
						onchange({ types: selectedTypes, relations: toggle(selectedRelations, relation) })}
					aria-label="Filter by permission {relation}"
				/>
				<label for="facet-relation-{relation}" class="flex-1 cursor-pointer truncate font-mono">
					{relation}
				</label>
				<span class="tabular-nums text-muted-foreground">{count}</span>
			</div>
		{/each}
	</section>

	<div class="text-muted-foreground mt-auto flex flex-col gap-2 pt-2 text-[0.8125rem]">
		<span class="tabular-nums">
			{shown} of {total} node{total === 1 ? '' : 's'} shown
		</span>
		{#if filtering}
			<Button
				size="sm"
				variant="outline"
				onclick={() => onchange({ types: new Set(), relations: new Set() })}
			>
				<RotateCcw size={12} /> Clear filters
			</Button>
		{/if}
	</div>
</div>
