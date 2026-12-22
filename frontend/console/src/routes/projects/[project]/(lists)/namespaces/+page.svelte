<script lang="ts">
	import { page } from '$app/state';
	import { labelFilterOf } from '#lib/data/labels.ts';
	import { showLabel } from '#lib/data/label-url.ts';
	import NamespaceRegistry from '#lib/data/NamespaceRegistry.svelte';
	import ProjectGate from '#lib/pages/ProjectGate.svelte';

	const project = $derived(page.params.project ?? '');
</script>

<ProjectGate {project}>
	{#snippet children(detail)}
		<NamespaceRegistry
			{project}
			warehouses={detail.warehouses.map((w) => w.id)}
			label={labelFilterOf(page.url)}
			onlabelchange={(label) => void showLabel(page.url, label)}
		/>
	{/snippet}
</ProjectGate>
