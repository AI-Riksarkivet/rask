<script lang="ts">
	import Link from '#lib/Link.svelte';
	import { resolve } from '$app/paths';
	import { goto } from '$app/navigation';
	// `/projects/<p>` — ONE project's Overview (ADR 0236): the place a reader is in. Its summary (a
	// search over its namespaces and tables, its warehouses, admins, hierarchy, labels, latest commits,
	// policies and lifecycle), and its warehouses, namespaces and tables as tabs, each a list of the
	// project's own with the writes it offers. Every rung below links to its page under this project.
	//
	// Gated by the catalog; every degrade state is named honestly rather than collapsed into "empty".
	import { FolderKanban, RefreshCw, ShieldAlert } from '@lucide/svelte';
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

	/** The Overview's tabs: its summary, then the project's warehouses, namespaces and tables. */
	const TABS = ['overview', 'warehouses', 'namespaces', 'tables'];
	// The tab is the address's (`?tab=`), so a tab is linkable, reload-stable and back-button-able.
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

	// The graph is a map: every rung below the project links to its page under this project.
	// `project` returns null: from `/projects/<id>`, the project rung IS this page.
	const rungHref: HierarchyHref = (rung) =>
		rung.level === 'project' ? null : objectHref(project, rung.level, rung.id);

	// The project's record first; its policies and events only once there is a project to read them for,
	// since a project the catalog does not show this caller has neither. Each read is one instance per
	// project, so a navigation reads the new project's with no latest-wins guard to hand-write.
	const projectRead = $derived(fetchProject(project));
	const answer = $derived(projectRead.current);
	const detail = $derived(answer?.ok ? answer.data : null);
	const lastStatus = $derived(answer === undefined ? 0 : answer.ok ? 200 : answer.status);
	const settled = $derived(answer !== undefined);

	const unauthorized = $derived(detail === null && settled && lastStatus === 401);
	// A 403 and a 404 read the same: the catalog keeps a project's existence to itself.
	const missing = $derived(detail === null && settled && [403, 404].includes(lastStatus));
	const offline = $derived(
		detail === null && settled && ![200, 401, 403, 404].includes(lastStatus),
	);

	// Read once the project is there to read them for.
	const visible = $derived(detail !== null);
	const reads = $derived(visible ? { policies: fetchProjectPolicies(project) } : null);
	const warehouseIds = $derived(detail?.warehouses.map((w) => w.id) ?? []);
</script>

<svelte:head><title>{project} · rask</title></svelte:head>

<div class="page">
	<header>
		<FolderKanban size={15} />
		<h1 class="mono">{project}</h1>
		{#if declaredInGit(detail)}<DeclaredInGit />{/if}
	</header>

	{#if unauthorized}
		<div class="empty">
			<ShieldAlert size={16} />
			<p>
				This stack is governed — <a
					href={resolve(`auth/login?redirect=${encodeURIComponent(page.url.pathname)}`)}>sign in</a
				> to view this project.
			</p>
		</div>
	{:else if missing}
		<!-- A project exists when its registry record does, not because a warehouse names it: one
		     created through POST /management/v1/projects may have no warehouse yet. The catalog answers
		     a reader who is neither an estate observer nor a member of the project exactly as it answers
		     a project that does not exist (404), so this says both, and tells the two apart for no one. -->
		<div class="empty" data-testid="project-not-visible">
			<p>
				No project <code class="mono">{project}</code> that you can see: it does not exist, or you hold
				no grant on it.
			</p>
		</div>
	{:else if offline}
		<div class="empty">
			<RefreshCw size={16} />
			<!-- status 0 is an unreachable catalog (§1.0), where no server answered at all — printing
			     "HTTP 0" would name a status nothing sent. -->
			<p>Catalog unreachable{lastStatus === 0 ? '' : ` (HTTP ${lastStatus})`}.</p>
		</div>
	{:else if detail === null || reads === null}
		<div class="empty"><p>Loading…</p></div>
	{:else}
		<DetailTabs tabs={TABS} active={tab} onselect={selectTab} />
		{#if tab === 'warehouses'}
			{#key project}<WarehouseAdmin {project} />{/key}
		{:else if tab === 'namespaces'}
			{#key project}
				<NamespaceRegistry
					{project}
					label={labelFilterOf(page.url)}
					onlabelchange={(label) => void showLabel(page.url, label)}
				/>
			{/key}
		{:else if tab === 'tables'}
			{#key project}
				<TableRegistry
					{project}
					label={labelFilterOf(page.url)}
					onlabelchange={(label) => void showLabel(page.url, label)}
				/>
			{/key}
		{:else}
			{#key project}
				<section><ProjectSearch {project} warehouses={warehouseIds} /></section>
			{/key}

			<section>
				<h2>Warehouses</h2>
				{#if detail.warehouses.length === 0}
					<p class="mut">No warehouses provisioned for this project.</p>
				{:else}
					<table>
						<thead><tr><th>warehouse</th><th>bucket</th><th>status</th></tr></thead>
						<tbody>
							{#each detail.warehouses as w (w.id)}
								<tr>
									<td>
										<!-- DOWN a rung: the warehouse's own catalog page. -->
										<Link class="mono whlink" href={objectHref(project, 'warehouse', w.id)}
											>{w.id}</Link
										>
									</td>
									<td class="mono">{w.bucket}</td>
									<td
										><span class={['chip mono', { off: w.status !== 'active' }]}>{w.status}</span
										></td
									>
								</tr>
							{/each}
						</tbody>
					</table>
				{/if}
			</section>

			<section>
				<h2>Admins</h2>
				{#if detail.admins.length === 0}
					<p class="mut">(none listed — FGA off or unavailable)</p>
				{:else}
					<div class="refs">
						<!-- Each admin as its principal key, what a grant names and the reader pastes; a role's
						     userset stays whole. -->
						{#each detail.admins as a (a)}<Subject
								value={principalKey(a)}
								class="bg-muted border-success/45 rounded-sm border px-1.5"
							/>{/each}
					</div>
				{/if}
			</section>

			<!-- The relationship the estate is built on — project › warehouse › namespace › table — drawn
		     under the project's own summary, which stays on the first screen. The view
		     (`#lib/flow/hierarchy`) takes the two rung reads as async props, so the catalog's gate is
		     enforced against this user's bearer. -->
			<section>
				<h2>Hierarchy</h2>
				<ProjectHierarchy
					{project}
					warehouses={detail.warehouses}
					fetchNamespaces={fetchWarehouseNamespaces}
					fetchTables={namespaceTables}
					hrefFor={rungHref}
				/>
			</section>

			<!-- The labels this project defines, which its objects' owners attach (ADR 0211). Keyed by the
		     project, so a form opened on one project cannot carry its draft into the next. -->
			{#key project}
				<ProjectLabels {project} />
			{/key}

			<section>
				<h2>Latest commits</h2>
				<ProjectCommits {project} warehouses={warehouseIds} limit={8} />
				<p class="mut">
					<Link href={projectHref(project, 'activity')}>All of this project’s activity →</Link>
				</p>
			</section>

			<!-- #65 the tenant's maintenance plane, keyed by the project so a draft never crosses tenants. -->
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

<style>
	.page {
		max-width: 960px;
		margin: 0 auto;
		padding: 40px 20px;
	}
	header {
		display: flex;
		align-items: center;
		gap: 8px;
		margin-bottom: 18px;
		color: var(--muted-foreground);
	}
	h1 {
		font-size: var(--text-xl);
		line-height: var(--text-xl--line-height);
		letter-spacing: var(--text-xl--letter-spacing);
		margin: 0;
		color: var(--foreground);
	}
	section {
		margin-bottom: 26px;
	}
	h2 {
		font-size: 14px;
		margin: 0 0 8px;
	}
	.mut {
		color: var(--muted-foreground);
		font-size: 12px;
		margin: 4px 0;
	}
	table {
		border-collapse: collapse;
		font-size: 12px;
		width: 100%;
	}
	th {
		text-align: left;
		color: var(--muted-foreground);
		font-weight: 500;
		padding: 3px 14px 3px 0;
		border-bottom: 1px solid var(--border);
	}
	td {
		padding: 5px 14px 5px 0;
		border-bottom: 1px solid color-mix(in srgb, var(--border) 45%, transparent);
	}
	td :global(.whlink) {
		color: var(--foreground);
		text-decoration: none;
	}
	td :global(.whlink:hover) {
		text-decoration: underline;
	}
	.chip {
		background: var(--muted);
		border: 1px solid color-mix(in srgb, var(--success) 45%, var(--border));
		border-radius: var(--radius-sm);
		padding: 0 7px;
	}
	.chip.off {
		border-color: color-mix(in srgb, var(--warning) 55%, var(--border));
	}
	.refs {
		display: flex;
		flex-wrap: wrap;
		gap: 6px;
	}
	.empty {
		display: flex;
		align-items: center;
		gap: 8px;
		color: var(--muted-foreground);
		padding: 32px 0;
	}
</style>
