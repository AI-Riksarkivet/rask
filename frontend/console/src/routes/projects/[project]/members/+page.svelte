<script lang="ts">
	// The direct members of a project. Somebody who is a member through a role is listed under Roles.
	import { UserRound } from '@lucide/svelte';
	import { page } from '$app/state';
	import { PROJECT_PAGE_NAMES } from '#lib/catalog-trail.ts';
	import PageHead from '#lib/PageHead.svelte';
	import ProjectMembers from '#lib/people/ProjectMembers.svelte';

	const project = $derived(page.params.project ?? '');
</script>

<svelte:head><title>{PROJECT_PAGE_NAMES.members} · {project} · rask</title></svelte:head>

<div class="flex w-full flex-col gap-4 px-6 py-6">
	<PageHead icon={UserRound} name={PROJECT_PAGE_NAMES.members}>
		Who holds access directly on project <strong>{project}</strong>: an admin administers it, a
		member works in it. Who holds one through a role is on Roles.
	</PageHead>
	{#key project}
		<ProjectMembers {project} />
	{/key}
</div>
