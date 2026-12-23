<script lang="ts">
	// The access graph's filter, by the kind of its nodes and by what its lines say. The counts must be those of the
	// unfiltered graph, so a facet that is off shows what it would bring back.
	import { Button } from '@ui-kit/core/button';
	import { Checkbox } from '@ui-kit/core/checkbox';
	import { RotateCcw } from '@lucide/svelte';
	import { capitalised } from '#lib/capitalised.ts';
	import { kindWords } from './asked-words.ts';
	import type { Facets } from './graph.ts';

	type Props = {
		typeCounts: ReadonlyMap<string, number>;
		relationCounts: ReadonlyMap<string, number>;
		facets: Facets;
		shown: number;
		total: number;
		onchange: (next: Facets) => void;
	};

	let { typeCounts, relationCounts, facets, shown, total, onchange }: Props = $props();

	const HEADING = 'text-muted-foreground text-xs';

	const types = $derived([...typeCounts.entries()].toSorted((a, b) => a[0].localeCompare(b[0])));
	const relations = $derived(
		[...relationCounts.entries()].toSorted((a, b) => b[1] - a[1] || a[0].localeCompare(b[0])),
	);
	const filtering = $derived(facets.types.size > 0 || facets.relations.size > 0);
	const kinds = (type: string): string => (type === 'user' ? 'people' : `${kindWords(type)}s`);

	// Returns a new Set: `$state` does not see a change made inside one.
	function toggle(set: ReadonlySet<string>, key: string): Set<string> {
		const next = new Set(set);
		if (next.has(key)) next.delete(key);
		else next.add(key);
		return next;
	}
</script>

<div class="flex max-h-96 flex-col gap-4 overflow-y-auto" data-slot="facet-rail">
	<section class="flex flex-col gap-1">
		<h3 class={HEADING}>Kind</h3>
		<!-- Do not wrap the checkbox in the <label>: Bits UI renders it as a <button>, and the label would
		     send each click to it a second time. -->
		{#each types as [type, count] (type)}
			<div class="flex items-center gap-2 py-0.5 text-sm">
				<Checkbox
					id="facet-type-{type}"
					checked={facets.types.has(type)}
					onCheckedChange={() => onchange({ ...facets, types: toggle(facets.types, type) })}
					aria-label="Show {kinds(type)}"
				/>
				<label for="facet-type-{type}" class="flex-1 cursor-pointer truncate">
					{capitalised(kinds(type))}
				</label>
				<span class="text-muted-foreground tabular-nums">{count}</span>
			</div>
		{/each}
	</section>

	<section class="flex flex-col gap-1">
		<h3 class={HEADING}>What a line says</h3>
		{#each relations as [relation, count] (relation)}
			<div class="flex items-center gap-2 py-0.5 text-sm">
				<Checkbox
					id="facet-relation-{relation}"
					checked={facets.relations.has(relation)}
					onCheckedChange={() =>
						onchange({ ...facets, relations: toggle(facets.relations, relation) })}
					aria-label="Show {relation}"
				/>
				<label for="facet-relation-{relation}" class="flex-1 cursor-pointer truncate">
					{capitalised(relation)}
				</label>
				<span class="text-muted-foreground tabular-nums">{count}</span>
			</div>
		{/each}
	</section>

	<div class="text-muted-foreground flex flex-col gap-2 text-sm">
		<span class="tabular-nums">{shown} of {total} shown</span>
		{#if filtering}
			<Button
				size="sm"
				variant="secondary"
				onclick={() => onchange({ types: new Set(), relations: new Set() })}
			>
				<RotateCcw aria-hidden="true" /> Show all
			</Button>
		{/if}
	</div>
</div>
