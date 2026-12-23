<script lang="ts">
	// What happened in a project: the writes to its tables and, for an estate admin, its governance changes.
	import { Activity } from '@lucide/svelte';
	import { page } from '$app/state';
	import ProjectActivity from '#lib/changes/ProjectActivity.svelte';
	import PageHead from '#lib/PageHead.svelte';
	import { PROJECT_PAGE_NAMES } from '#lib/catalog-trail.ts';
	import ProjectGate from '#lib/pages/ProjectGate.svelte';

	const project = $derived(page.params.project ?? '');
</script>

<svelte:head><title>{PROJECT_PAGE_NAMES.activity} · {project} · rask</title></svelte:head>

<div class="flex w-full flex-col gap-6 px-6 py-6">
	<ProjectGate {project}>
		{#snippet header()}<PageHead icon={Activity} name={PROJECT_PAGE_NAMES.activity} />{/snippet}
		{#snippet children(detail)}
			<ProjectActivity {project} warehouses={detail.warehouses.map((w) => w.id)} />
		{/snippet}
	</ProjectGate>
</div>
