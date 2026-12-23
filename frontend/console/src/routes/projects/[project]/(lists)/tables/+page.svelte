<script lang="ts">
	import { page } from '$app/state';
	import TableRegistry from '#lib/data/TableRegistry.svelte';
	import ProjectGate from '#lib/pages/ProjectGate.svelte';

	const project = $derived(page.params.project ?? '');
</script>

<ProjectGate {project}>
	{#snippet children(detail)}
		<TableRegistry {project} warehouses={detail.warehouses} />
	{/snippet}
</ProjectGate>
