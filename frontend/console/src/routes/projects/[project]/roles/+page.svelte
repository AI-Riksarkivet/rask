<script lang="ts">
	// A project's Roles: each role, what it is for and who is in it, and, for whoever the catalog lets
	// do so, create a role, add and remove who is in it, and delete it, through the role doors. A role
	// is granted like a person, on the project's Members and on any object's Access.
	import { IdCard } from '@lucide/svelte';
	import { page } from '$app/state';
	import { PROJECT_PAGE_NAMES } from '#lib/catalog-trail.ts';
	import ProjectRoles from '#lib/people/ProjectRoles.svelte';

	const project = $derived(page.params.project ?? '');
</script>

<svelte:head><title>{PROJECT_PAGE_NAMES.roles} · {project} · rask</title></svelte:head>

<div class="mx-auto flex w-full max-w-[960px] flex-col gap-4 px-5 pt-10 pb-10">
	<header class="flex items-center gap-2">
		<IdCard class="text-muted-foreground size-4" aria-hidden="true" />
		<h1 class="text-xl font-semibold">{PROJECT_PAGE_NAMES.roles}</h1>
	</header>
	<p class="text-muted-foreground text-sm">
		The roles of project <span class="font-mono">{project}</span>: each is granted like a person,
		and whoever is in it holds what it is granted.
	</p>
	{#key project}
		<ProjectRoles {project} />
	{/key}
</div>
