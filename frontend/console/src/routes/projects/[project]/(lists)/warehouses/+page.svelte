<script lang="ts">
	import { page } from '$app/state';
	import WarehouseAdmin from '#lib/data/WarehouseAdmin.svelte';
	import ProjectGate from '#lib/pages/ProjectGate.svelte';

	const project = $derived(page.params.project ?? '');
</script>

<ProjectGate {project}>
	<WarehouseAdmin {project} />
</ProjectGate>
