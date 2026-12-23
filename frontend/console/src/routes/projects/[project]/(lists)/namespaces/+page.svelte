<script lang="ts">
	import { page } from '$app/state';
	import NamespaceRegistry from '#lib/data/NamespaceRegistry.svelte';
	import ProjectGate from '#lib/pages/ProjectGate.svelte';

	const project = $derived(page.params.project ?? '');
</script>

<ProjectGate {project}>
	{#snippet children(detail)}
		<NamespaceRegistry {project} warehouses={detail.warehouses} />
	{/snippet}
</ProjectGate>
