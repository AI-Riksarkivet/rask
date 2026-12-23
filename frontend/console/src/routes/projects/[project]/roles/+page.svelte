<script lang="ts">
	// The roles of a project and who is in them.
	import { IdCard } from '@lucide/svelte';
	import { page } from '$app/state';
	import { PROJECT_PAGE_NAMES } from '#lib/catalog-trail.ts';
	import PageHead from '#lib/PageHead.svelte';
	import ProjectRoles from '#lib/people/ProjectRoles.svelte';

	const project = $derived(page.params.project ?? '');
</script>

<svelte:head><title>{PROJECT_PAGE_NAMES.roles} · {project} · rask</title></svelte:head>

<div class="flex w-full flex-col gap-4 px-6 py-6">
	<PageHead icon={IdCard} name={PROJECT_PAGE_NAMES.roles}>
		The roles of project <strong>{project}</strong>: each is granted like a person, and whoever is
		in it holds what it is granted.
	</PageHead>
	{#key project}
		<ProjectRoles {project} />
	{/key}
</div>
