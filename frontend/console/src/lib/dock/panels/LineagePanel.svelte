<script lang="ts">
	// What the table on the bench was written from, and what was written from it.
	import TableLineage from '#lib/data/TableLineage.svelte';
	import { benchHref } from '#lib/dock/bench.svelte.ts';
	import TablePanel from './TablePanel.svelte';
</script>

<TablePanel>
	{#snippet children(table, detail)}
		<TableLineage {table} lastWrite={detail.lastWrite} frame="panel" hrefOf={benchHref} />
	{/snippet}
</TablePanel>
