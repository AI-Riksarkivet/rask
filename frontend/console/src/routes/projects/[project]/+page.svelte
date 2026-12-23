<script lang="ts">
	// A project's start page: what is in it, who runs it and what changed.
	import { FolderKanban } from '@lucide/svelte';
	import * as Empty from '@ui-kit/core/empty';
	import { page } from '$app/state';
	import Link from '#lib/Link.svelte';
	import ProjectCommits from '#lib/ProjectCommits.svelte';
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

	const project = $derived(page.params.project ?? '');

	// The project itself gets no link, because it is this page.
	const levelHref: HierarchyHref = (level) =>
		level.level === 'project' ? null : objectHref(project, level.level, level.id);
</script>

<svelte:head><title>{project} · rask</title></svelte:head>

<div class="min-w-0 px-6 py-6">
	<ProjectGate {project}>
		{#snippet header(detail)}
			<header class="text-muted-foreground mb-4 flex items-center gap-2">
				<FolderKanban size={15} />
				<h1 class="text-foreground font-mono text-xl">{project}</h1>
				{#if declaredInGit(detail)}<DeclaredInGit />{/if}
			</header>
		{/snippet}
		{#snippet children(detail)}
			{@const warehouseIds = detail.warehouses.map((w) => w.id)}
			<section class="mb-7"><ProjectSearch {project} warehouses={warehouseIds} /></section>

			<section class="mb-7">
				<h2 class="mb-2 text-sm">Admins</h2>
				{#if detail.admins.length === 0}
					<Empty.Root size="sm" align="start">
						<Empty.Title>No admins listed: access control is off or could not be read.</Empty.Title>
					</Empty.Root>
				{:else}
					<div class="flex flex-wrap gap-1.5">
						{#each detail.admins as a (a)}<Subject
								value={principalKey(a)}
								class="bg-muted border-success/45 rounded-sm border px-1.5"
							/>{/each}
					</div>
				{/if}
			</section>

			<section class="mb-7">
				<h2 class="mb-2 text-sm">Hierarchy</h2>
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
				<h2 class="mb-2 text-sm">Latest commits</h2>
				<ProjectCommits {project} warehouses={warehouseIds} limit={8} />
				<p class="text-muted-foreground my-1 text-sm">
					<Link href={projectHref(project, 'activity')}>All of this project’s activity →</Link>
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
