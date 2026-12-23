<script lang="ts">
	// Above a list's rows: its search, its filters, and at the right how many there are.
	import type { Snippet } from 'svelte';
	import { SearchInput } from '@ui-kit/core/search-input';
	import { figure, plural } from '#lib/plural.ts';
	import type { ListView } from './list-view.svelte.ts';

	let {
		view,
		noun,
		kept,
		total,
		filters = undefined,
		beside = undefined,
	}: {
		view: ListView;
		/** One of what is listed: `table`. */
		noun: string;
		/** How many the search and the filters leave. */
		kept: number;
		/** How many there are; `null` where it is not known. */
		total: number | null;
		filters?: Snippet;
		/** Beside the count. */
		beside?: Snippet;
	} = $props();
</script>

<div class="mb-2.5 flex min-h-8 flex-wrap items-center gap-2">
	<SearchInput
		label="Search {noun}s"
		placeholder="Search {noun}s…"
		bind:value={() => view.typed, (text) => view.type(text)}
	/>
	{@render filters?.()}
	<div class="text-muted-foreground ml-auto flex items-baseline gap-3 text-sm">
		{@render beside?.()}
		{#if total !== null}
			<span class="tabular-nums" aria-live="polite" data-testid="list-count"
				>{kept === total ? '' : `${figure(kept)} of `}{plural(total, noun)}</span
			>
		{/if}
	</div>
</div>
