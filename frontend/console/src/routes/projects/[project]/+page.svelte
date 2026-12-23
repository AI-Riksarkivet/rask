<script lang="ts">
	// A project's start page: what is in it, who runs it and what changed.
	import { page } from '$app/state';
	import LatestChanges from '#lib/changes/LatestChanges.svelte';
	import Link, { TEXT_LINK } from '#lib/Link.svelte';
	import ProjectDangerZone from '#lib/ProjectDangerZone.svelte';
	import ProjectMaintenance from '#lib/ProjectMaintenance.svelte';
	import ProjectSearch from '#lib/ProjectSearch.svelte';
	import { Subject } from '#lib/access/identity/index.ts';
	import { principalKey } from '#lib/access/principal.ts';
	import DeclaredInGit, { declaredInGit } from '#lib/data/DeclaredInGit.svelte';
	import ProjectLabels from '#lib/data/ProjectLabels.svelte';
	import { fetchWarehouseNamespaces } from '#lib/data/remote/warehouses.api.ts';
	import { ProjectHierarchy, type HierarchyHref } from '#lib/flow/hierarchy/index.ts';
	import ProjectGate from '#lib/pages/ProjectGate.svelte';
	import { fetchProjectPolicies } from '#lib/remote/policies.api.ts';
	import { namespaceTables } from '#lib/remote/warehouses.api.ts';
	import { objectHref, projectHref } from '#lib/scope.ts';
	import NothingHere from '#lib/NothingHere.svelte';
	import PageHead from '#lib/PageHead.svelte';
	import { KIND_ICONS } from '#lib/kind-icons.ts';

	const project = $derived(page.params.project ?? '');

	// The project itself gets no link, because it is this page.
	const levelHref: HierarchyHref = (level) =>
		level.level === 'project' ? null : objectHref(project, level.level, level.id);
</script>

<svelte:head><title>{project} · rask</title></svelte:head>

<div class="min-w-0 px-6 py-6">
	<ProjectGate {project}>
		{#snippet header(detail)}
			<PageHead class="mb-4" icon={KIND_ICONS.project} name={project}>
				{#snippet beside()}{#if declaredInGit(detail)}<DeclaredInGit />{/if}{/snippet}
			</PageHead>
		{/snippet}
		{#snippet children(detail)}
			{@const warehouseIds = detail.warehouses.map((w) => w.id)}
			<section class="mb-7"><ProjectSearch {project} warehouses={warehouseIds} /></section>

			<section class="mb-7">
				<h2 class="mb-2 text-base">Admins</h2>
				{#if detail.admins.length === 0}
					<NothingHere>No admins listed: access control is off or could not be read.</NothingHere>
				{:else}
					<div class="flex flex-wrap gap-x-5 gap-y-1 text-sm">
						{#each detail.admins as a (a)}<Subject value={principalKey(a)} />{/each}
					</div>
				{/if}
			</section>

			<section class="mb-7">
				<h2 class="mb-2 text-base">Hierarchy</h2>
				<ProjectHierarchy
					{project}
					warehouses={detail.warehouses}
					fetchNamespaces={fetchWarehouseNamespaces}
					fetchTables={namespaceTables}
					hrefFor={levelHref}
				/>
			</section>

			<ProjectLabels {project} />

			<section class="mb-7">
				<h2 class="mb-2 text-base">Latest</h2>
				<LatestChanges {project} warehouses={warehouseIds} />
				<p class="text-muted-foreground mt-2 text-sm">
					<Link class={TEXT_LINK} href={projectHref(project, 'activity')}
						>All of this project’s activity</Link
					>
				</p>
			</section>

			<ProjectMaintenance
				{project}
				read={fetchProjectPolicies(project)}
				declared={declaredInGit(detail)}
			/>

			<ProjectDangerZone
				{project}
				warehouses={detail.warehouses.length}
				declared={declaredInGit(detail)}
			/>
		{/snippet}
	</ProjectGate>
</div>
