<script lang="ts">
	// The direct members of a project. Somebody who is a member through a role is listed under Roles.
	import { UserRound } from '@lucide/svelte';
	import { page } from '$app/state';
	import { PROJECT_PAGE_NAMES } from '#lib/catalog-trail.ts';
	import ProjectMembers from '#lib/people/ProjectMembers.svelte';

	const project = $derived(page.params.project ?? '');
</script>

<svelte:head><title>{PROJECT_PAGE_NAMES.members} · {project} · rask</title></svelte:head>

<div class="flex w-full flex-col gap-4 px-6 py-6">
	<header class="flex items-center gap-2">
		<UserRound class="text-muted-foreground size-4" aria-hidden="true" />
		<h1 class="text-xl">{PROJECT_PAGE_NAMES.members}</h1>
	</header>
	<p class="text-muted-foreground max-w-[78ch] text-sm">
		Who holds access directly on project <span class="font-mono">{project}</span>: an admin
		administers it, a member works in it. Who holds one through a role is on Roles.
	</p>
	{#key project}
		<ProjectMembers {project} />
	{/key}
</div>
