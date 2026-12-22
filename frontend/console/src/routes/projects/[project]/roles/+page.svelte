<script lang="ts">
	// The roles of a project and who is in them.
	import { IdCard } from '@lucide/svelte';
	import { page } from '$app/state';
	import { PROJECT_PAGE_NAMES } from '#lib/catalog-trail.ts';
	import ProjectRoles from '#lib/people/ProjectRoles.svelte';

	const project = $derived(page.params.project ?? '');
</script>

<svelte:head><title>{PROJECT_PAGE_NAMES.roles} · {project} · rask</title></svelte:head>

<div class="flex w-full flex-col gap-4 px-6 py-6">
	<header class="flex items-center gap-2">
		<IdCard class="text-muted-foreground size-4" aria-hidden="true" />
		<h1 class="text-xl">{PROJECT_PAGE_NAMES.roles}</h1>
	</header>
	<p class="text-muted-foreground max-w-[78ch] text-sm">
		The roles of project <span class="font-mono">{project}</span>: each is granted like a person,
		and whoever is in it holds what it is granted.
	</p>
	{#key project}
		<ProjectRoles {project} />
	{/key}
</div>
