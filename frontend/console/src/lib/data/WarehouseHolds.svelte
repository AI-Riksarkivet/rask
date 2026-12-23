<script module lang="ts">
	import { countOf, plural } from '#lib/plural.ts';

	/** `13 tables in 12 namespaces`, or null for nothing at all. */
	export const holdsInWords = (counts: { tables: number; namespaces: number }): string | null =>
		counts.tables === 0 && counts.namespaces === 0
			? null
			: `${countOf(counts.tables, 'table')} in ${plural(counts.namespaces, 'namespace')}`;
</script>

<script lang="ts">
	// How much is in a warehouse. What the reader may not see counts too.
	import { capitalised } from '#lib/capitalised.ts';
	import { fetchWarehouseCounts } from './remote/warehouses.api.ts';

	let { warehouse }: { warehouse: string } = $props();

	const read = $derived(fetchWarehouseCounts({ warehouse }));
	const answer = $derived(read.current);
</script>

{#if answer?.ok}
	{capitalised(holdsInWords(answer.data) ?? 'nothing yet')}
{:else if answer !== undefined || read.error !== undefined}
	<span class="text-muted-foreground">Not read</span>
{:else}
	<span class="text-muted-foreground">Reading…</span>
{/if}
