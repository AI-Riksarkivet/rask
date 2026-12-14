<script lang="ts">
	// A project's Activity (ADR 0236): the commits to its tables the catalog's commit feed shows the
	// reader, and, for a reader the catalog lets read the governance feed (an estate admin), the
	// governance changes on the project and its warehouses. Anyone else is told where that feed is.
	import { Activity } from '@lucide/svelte';
	import { page } from '$app/state';
	import { Spinner } from '@riksarkivet/ui/spinner';
	import ProjectActivity from '#lib/ProjectActivity.svelte';
	import ProjectCommits from '#lib/ProjectCommits.svelte';
	import { PROJECT_PAGE_NAMES } from '#lib/catalog-trail.ts';
	import { isEstateAdmin } from '#lib/estate-admin.ts';
	import { fetchProject, projectEvents } from '#lib/remote/warehouses.api.ts';

	const project = $derived(page.params.project ?? '');
	const read = $derived(fetchProject(project));
	const answer = $derived(read.current);
	const warehouses = $derived(answer?.ok ? answer.data.warehouses.map((w) => w.id) : null);
	// The events feed is estate-admin gated at the catalog, so it is read only for an estate admin.
	const events = $derived(
		warehouses !== null && isEstateAdmin(page.data.me)
			? projectEvents({ project, warehouses })
			: null,
	);
</script>

<svelte:head><title>{PROJECT_PAGE_NAMES.activity} · {project} · rask</title></svelte:head>

<div class="flex w-full flex-col gap-6 px-6 py-6">
	<header class="flex items-center gap-2">
		<Activity class="text-muted-foreground size-4" aria-hidden="true" />
		<h1 class="text-xl">{PROJECT_PAGE_NAMES.activity}</h1>
	</header>
	{#if answer === undefined}
		<Spinner label="Loading the project…" showLabel />
	{:else if !answer.ok}
		<p class="text-muted-foreground text-sm" data-testid="project-not-visible" role="status">
			{#if [403, 404].includes(answer.status)}
				No project <code class="font-mono">{project}</code> that you can see: it does not exist, or you
				hold no grant on it.
			{:else}
				The project could not be read ({answer.status === 0
					? 'unreachable'
					: `HTTP ${answer.status}`}).
			{/if}
		</p>
	{:else}
		<section class="flex flex-col gap-2">
			<h2 class="text-sm">Commits</h2>
			<ProjectCommits {project} warehouses={warehouses ?? []} />
		</section>
		<ProjectActivity read={events} />
	{/if}
</div>
