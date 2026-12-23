<script lang="ts">
	// The tables of every project that the reader may see. A click on one puts it on the bench.
	import TableRegistry from '#lib/data/TableRegistry.svelte';
	import { benchHref } from '#lib/dock/bench.svelte.ts';
</script>

<div class="bg-background h-full min-h-0 overflow-auto">
	<TableRegistry project={null} frame="panel" hrefOf={benchHref} />
</div>
