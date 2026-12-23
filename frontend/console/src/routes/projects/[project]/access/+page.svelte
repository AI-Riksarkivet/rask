<script lang="ts">
	// Who can do what in a project. A grant on it reaches everything in it.
	import { ShieldCheck } from '@lucide/svelte';
	import { page } from '$app/state';
	import PageHead from '#lib/PageHead.svelte';
	import ObjectAccess from '#lib/access/ObjectAccess.svelte';
	import { PROJECT_PAGE_NAMES } from '#lib/catalog-trail.ts';

	const project = $derived(page.params.project ?? '');
</script>

<svelte:head><title>{PROJECT_PAGE_NAMES.access} · {project} · rask</title></svelte:head>

<div class="flex w-full flex-col gap-4 px-6 py-6">
	<PageHead icon={ShieldCheck} name={PROJECT_PAGE_NAMES.access}>
		Who can do what in all of project <strong>{project}</strong>. Someone who may use only one
		warehouse, namespace or table is listed on the page of that one.
	</PageHead>
	{#key project}
		<ObjectAccess kind="project" id={project} />
	{/key}
</div>
