<script lang="ts">
	// The tables of every project that the reader may see.
	import TableRegistry from '#lib/data/TableRegistry.svelte';

	let label = $state('');
</script>

<div class="bg-background h-full min-h-0 overflow-auto">
	<TableRegistry project={null} {label} onlabelchange={(next) => (label = next)} frame="panel" />
</div>
