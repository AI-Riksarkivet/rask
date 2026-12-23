<script lang="ts">
	import { page } from '$app/state';
	import WarehouseRegistry from '#lib/data/WarehouseRegistry.svelte';
	import ProjectGate from '#lib/pages/ProjectGate.svelte';

	const project = $derived(page.params.project ?? '');
</script>

<ProjectGate {project}>
	<WarehouseRegistry {project} />
</ProjectGate>
