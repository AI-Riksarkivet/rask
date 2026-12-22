<script lang="ts">
	import Link from '#lib/Link.svelte';
	import { resolve } from '$app/paths';
	import { goto } from '$app/navigation';
	// A project's start page: a summary, and its warehouses, namespaces and tables as tabs.
	import { FolderKanban } from '@lucide/svelte';
	import * as Alert from '@ui-kit/core/alert';
	import * as Empty from '@ui-kit/core/empty';
	import { Spinner } from '@ui-kit/core/spinner';
	import { ProjectHierarchy, type HierarchyHref } from '#lib/flow/hierarchy/index.ts';
	import { page } from '$app/state';
	import ProjectCommits from '#lib/ProjectCommits.svelte';
	import ProjectSearch from '#lib/ProjectSearch.svelte';
	import DetailTabs from '#lib/data/DetailTabs.svelte';
	import WarehouseAdmin from '#lib/data/WarehouseAdmin.svelte';
	import NamespaceRegistry from '#lib/data/NamespaceRegistry.svelte';
	import TableRegistry from '#lib/data/TableRegistry.svelte';
	import { labelFilterOf } from '#lib/data/labels.ts';
	import { showLabel } from '#lib/data/label-url.ts';
	import { objectHref, projectHref } from '#lib/scope.ts';
	import ProjectDangerZone from '#lib/ProjectDangerZone.svelte';
	import ProjectMaintenance from '#lib/ProjectMaintenance.svelte';
	import { Subject } from '#lib/access/identity/index.ts';
	import { principalKey } from '#lib/access/principal.ts';
	import { fetchProjectPolicies } from '#lib/remote/policies.api.ts';
	import { fetchProject, namespaceTables } from '#lib/remote/warehouses.api.ts';
	import { fetchWarehouseNamespaces } from '#lib/data/remote/warehouses.api.ts';
	import ProjectLabels from '#lib/data/ProjectLabels.svelte';
	import DeclaredInGit, { declaredInGit } from '#lib/data/DeclaredInGit.svelte';

	const project = $derived(page.params.project ?? '');

	const TABS = ['overview', 'warehouses', 'namespaces', 'tables'];
	// The open tab is `?tab=`, so that it can be linked to.
	const tab = $derived.by(() => {
		const wanted = page.url.searchParams.get('tab') ?? 'overview';
		return TABS.includes(wanted) ? wanted : 'overview';
	});
	function selectTab(next: string): void {
		const url = new URL(page.url.href);
		url.searchParams.delete('label');
		if (next === 'overview') url.searchParams.delete('tab');
		else url.searchParams.set('tab', next);
		// eslint-disable-next-line svelte/no-navigation-without-resolve -- the current page's own URL with a new tab parameter
		void goto(url, { replace: true, reset: false });
	}

	// The project itself gets no link, because it is this page.
	const levelHref: HierarchyHref = (level) =>
		level.level === 'project' ? null : objectHref(project, level.level, level.id);

	const projectRead = $derived(fetchProject(project));
	const answer = $derived(projectRead.current);
	const detail = $derived(answer?.ok ? answer.data : null);
	const lastStatus = $derived(answer === undefined ? 0 : answer.ok ? 200 : answer.status);
	const settled = $derived(answer !== undefined);

	const unauthorized = $derived(detail === null && settled && lastStatus === 401);
	// The same words for a 403 and a 404, so that they do not tell that the project exists.
	const missing = $derived(detail === null && settled && [403, 404].includes(lastStatus));
	const offline = $derived(
		detail === null && settled && ![200, 401, 403, 404].includes(lastStatus),
	);

	const visible = $derived(detail !== null);
	const reads = $derived(visible ? { policies: fetchProjectPolicies(project) } : null);
	const warehouseIds = $derived(detail?.warehouses.map((w) => w.id) ?? []);
</script>

<svelte:head><title>{project} · rask</title></svelte:head>

<div class="min-w-0 px-6 py-6">
	<header class="text-muted-foreground mb-4 flex items-center gap-2">
		<FolderKanban size={15} />
		<h1 class="text-foreground font-mono text-xl">{project}</h1>
		{#if declaredInGit(detail)}<DeclaredInGit />{/if}
	</header>

	{#if unauthorized}
		<Alert.Root variant="warning" size="sm" class="text-sm">
			<Alert.Title>
				You are signed out. <a
					class="underline"
					href={resolve(`auth/login?redirect=${encodeURIComponent(page.url.pathname)}`)}>Sign in</a
				> to see this project.
			</Alert.Title>
		</Alert.Root>
	{:else if missing}
		<Empty.Root size="sm" align="start" data-testid="project-not-visible">
			<Empty.Title>
				No project <code class="font-mono">{project}</code> that you can see: it does not exist, or you
				hold no grant on it.
			</Empty.Title>
		</Empty.Root>
	{:else if offline}
		<!-- Status 0 means that nothing answered, so there is no HTTP status to print. -->
		<Alert.Root variant="destructive" size="sm" class="text-sm">
			<Alert.Title
				>The catalog could not be reached{lastStatus === 0
					? ''
					: ` (HTTP ${lastStatus})`}.</Alert.Title
			>
		</Alert.Root>
	{:else if detail === null || reads === null}
		<Spinner label="Reading the project…" showLabel />
	{:else}
		<DetailTabs tabs={TABS} active={tab} onselect={selectTab} />
		{#if tab === 'warehouses'}
			{#key project}<WarehouseAdmin {project} />{/key}
		{:else if tab === 'namespaces'}
			{#key project}
				<NamespaceRegistry
					{project}
					warehouses={warehouseIds}
					label={labelFilterOf(page.url)}
					onlabelchange={(label) => void showLabel(page.url, label)}
				/>
			{/key}
		{:else if tab === 'tables'}
			{#key project}
				<TableRegistry
					{project}
					warehouses={warehouseIds}
					label={labelFilterOf(page.url)}
					onlabelchange={(label) => void showLabel(page.url, label)}
				/>
			{/key}
		{:else}
			{#key project}
				<section class="mb-7"><ProjectSearch {project} warehouses={warehouseIds} /></section>
			{/key}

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

			<!-- The key drops an open form's draft when another project is opened. -->
			{#key project}
				<ProjectLabels {project} />
			{/key}

			<section class="mb-7">
				<h2 class="mb-2 text-sm">Latest commits</h2>
				<ProjectCommits {project} warehouses={warehouseIds} limit={8} />
				<p class="text-muted-foreground my-1 text-sm">
					<Link href={projectHref(project, 'activity')}>All of this project’s activity →</Link>
				</p>
			</section>

			{#key project}
				<ProjectMaintenance {project} read={reads.policies} />
			{/key}

			<ProjectDangerZone
				{project}
				warehouses={detail.warehouses.length}
				declared={declaredInGit(detail)}
			/>
		{/if}
	{/if}
</div>
