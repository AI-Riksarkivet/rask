<script lang="ts">
	// A project's start page: where its tables are, what changed, and what its Settings hold.
	import { page } from '$app/state';
	import LatestChanges from '#lib/changes/LatestChanges.svelte';
	import DeclaredInGit, { declaredInGit } from '#lib/data/DeclaredInGit.svelte';
	import { fetchTablePlaces } from '#lib/data/remote/warehouses.api.ts';
	import { KIND_ICONS } from '#lib/kind-icons.ts';
	import Link, { TEXT_LINK } from '#lib/Link.svelte';
	import PageHead from '#lib/PageHead.svelte';
	import ProjectGate from '#lib/pages/ProjectGate.svelte';
	import ProjectFacts from '#lib/ProjectFacts.svelte';
	import ProjectSettings from '#lib/ProjectSettings.svelte';
	import ProjectSummaryLine from '#lib/ProjectSummaryLine.svelte';
	import { projectHref } from '#lib/scope.ts';
	import TablePlaces from '#lib/TablePlaces.svelte';

	const project = $derived(page.params.project ?? '');
</script>

<svelte:head><title>{project} · rask</title></svelte:head>

<div class="min-w-0 px-6 py-6">
	<ProjectGate {project}>
		{#snippet header(detail)}
			{#if detail === null}
				<PageHead class="mb-4" icon={KIND_ICONS.project} name={project} />
			{/if}
		{/snippet}
		{#snippet children(detail)}
			{@const ids = detail.warehouses.map((w) => w.id)}
			{@const places = fetchTablePlaces(ids)}
			<PageHead icon={KIND_ICONS.project} name={project}>
				{#snippet beside()}{#if declaredInGit(detail)}<DeclaredInGit />{/if}{/snippet}
				{#snippet actions()}<ProjectSettings {detail} />{/snippet}
				<ProjectSummaryLine {detail} places={places.current} />
			</PageHead>

			<div class="mt-8 grid grid-cols-2 gap-x-12">
				<section class="min-w-0">
					<h2 class="mb-3 text-base">Where the tables are</h2>
					<TablePlaces
						{project}
						warehouses={ids}
						answer={places.current}
						onretry={() => void places.refresh()}
					/>
				</section>
				<section class="min-w-0">
					<div class="mb-3 flex items-baseline justify-between gap-4">
						<h2 class="text-base">Latest changes</h2>
						<Link
							class={['text-muted-foreground text-sm', TEXT_LINK]}
							href={projectHref(project, 'activity')}>All activity</Link
						>
					</div>
					<LatestChanges {project} warehouses={ids} />
				</section>
			</div>

			<div class="mt-10 border-t pt-4"><ProjectFacts {project} /></div>
		{/snippet}
	</ProjectGate>
</div>
