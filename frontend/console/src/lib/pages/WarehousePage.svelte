<script lang="ts">
	import Link from '#lib/Link.svelte';
	// A warehouse's page, under its project (`/projects/<p>/warehouses/<id>`) or, for the estate's own,
	// under `/estate/warehouses/<id>` — the warehouse rung of the hierarchy (goal cond 3): the registry record
	// (project, bucket, status, root) + the namespaces directly under it, from the spec's
	// ListNamespaces on the warehouse's own name — the same listing the delete door reads for what the
	// warehouse still holds, so an empty namespace is listed here as it is refused there (#66). The
	// table registry only ENRICHES each namespace with the count of tables in it and beneath it.
	//
	// The estate's own warehouse has no registry record: its record read is a 404 while the root
	// listing names it, and the page says what it is rather than that it is missing.
	import { RefreshCw, ShieldAlert, Warehouse as WarehouseIcon } from '@lucide/svelte';
	import { resolve } from '$app/paths';
	import { page } from '$app/state';
	import type { Warehouse } from '#lib/data/catalog.ts';
	import { fetchTables } from '#lib/data/remote/catalog.api.ts';
	import {
		fetchServedWarehouses,
		fetchWarehouse,
		fetchWarehouseNamespaces,
		fetchWarehouses,
	} from '#lib/data/remote/warehouses.api.ts';
	import { estateWarehouseIds } from '#lib/data/project-of.ts';
	import DeclaredInGit, { declaredInGit } from '#lib/data/DeclaredInGit.svelte';
	import WarehouseTrash from '#lib/data/WarehouseTrash.svelte';
	import { childId, leafSegment } from '#lib/api/identifiers.ts';
	import { GrantsPanel } from '#lib/access/grants-panel/index.ts';
	import { namespaceHref, projectHref, type Scope } from '#lib/scope.ts';
	import ScopeCheck from './ScopeCheck.svelte';

	let { scope, id }: { scope: Scope; id: string } = $props();

	// The record, the warehouse's own listing, the table registry and the root listing, read together;
	// the page settles once all four have answered. Each is one instance per argument, so a navigation
	// reads the new warehouse's with no latest-wins guard to hand-write.
	const reads = $derived({
		wh: fetchWarehouse(id),
		ns: fetchWarehouseNamespaces(id),
		tables: fetchTables(),
		served: fetchServedWarehouses(),
	});
	const whRes = $derived(reads.wh.current);
	const nsRes = $derived(reads.ns.current);
	const tRes = $derived(reads.tables.current);
	const served = $derived(reads.served.current);
	const settled = $derived(
		whRes !== undefined && nsRes !== undefined && tRes !== undefined && served !== undefined,
	);

	const wh = $derived(settled && whRes?.ok ? whRes.data : null);
	const lastStatus = $derived(!settled || whRes === undefined ? 0 : whRes.ok ? 200 : whRes.status);
	// The warehouse's listing. `null` = the read itself failed (rendered as its own honest state, never
	// silently collapsed into "no namespaces" — that collapse was the #66 bug's shape).
	const bound = $derived(settled && nsRes?.ok ? [...nsRes.data.namespaces].sort() : null);
	const tables = $derived(settled && tRes?.ok ? tRes.data.tables : null);
	/** The root listing names this id and the registry lists no record of it: the estate's own
	 *  (`estateWarehouseIds`), known by its id and never by a refused or missing record. */
	const registered = $derived(whRes?.ok === false ? fetchWarehouses() : null);
	const estate = $derived(
		settled &&
			whRes?.ok === false &&
			(estateWarehouseIds(served, registered?.current)?.includes(id) ?? false),
	);

	const unauthorized = $derived(wh === null && settled && lastStatus === 401);
	const denied = $derived(wh === null && settled && lastStatus === 403);
	const missing = $derived(
		wh === null && settled && lastStatus === 404 && registered?.current !== undefined && !estate,
	);
	const offline = $derived(wh === null && settled && ![200, 401, 403, 404].includes(lastStatus));

	/** Read all four again (an undrop changed what the warehouse lists): each call re-reads unless a
	 *  read of it is already out, as the undrop's own refresh is. */
	function load(): void {
		fetchWarehouse(id);
		fetchWarehouseNamespaces(id);
		fetchTables();
		fetchServedWarehouses();
	}

	// The warehouse's namespaces: the LIST is the warehouse's own listing, verbatim — including a
	// namespace with zero tables, which is exactly what the delete door will refuse on. The table
	// registry only decorates each namespace with the tables it holds, its nested namespaces' included,
	// since a namespace that only groups others holds every one of its tables beneath it (0 when the
	// table read failed or none is visible: the count is enrichment, so its absence never hides a row).
	const namespaces = $derived.by(() => {
		if (bound === null) return [];
		return bound.map((ns) => {
			const prefix = childId(ns, '');
			return { ns, count: (tables ?? []).filter((t) => t.startsWith(prefix)).length };
		});
	});

	function statusOf(w: Warehouse): string {
		return w.status ?? 'active';
	}
</script>

{#snippet namespaceList()}
	<section>
		<h2>Namespaces</h2>
		<p class="mut">
			Directly under this warehouse, as the catalog lists them — the same listing the delete door
			reads. Each counts the tables you can see in it and in the namespaces beneath it.
		</p>
		{#if bound === null}
			<p class="mut">
				This warehouse’s namespaces could not be listed right now, so the list is not shown.
			</p>
		{:else if namespaces.length === 0}
			<p class="mut">No namespaces in this warehouse that you can see.</p>
		{:else}
			<!-- What the count holds is said once, in its column's heading, and each row prints the number. -->
			<table class="list">
				<thead><tr><th>namespace</th><th class="count">tables, nested included</th></tr></thead>
				<tbody>
					{#each namespaces as { ns, count } (ns)}
						<tr>
							<td
								><Link class="row mono" href={namespaceHref(scope, ns)}>{leafSegment(ns)}</Link></td
							>
							<td class="count">{count}</td>
						</tr>
					{/each}
				</tbody>
			</table>
		{/if}
	</section>
{/snippet}

<svelte:head><title>{id} · warehouses · rask</title></svelte:head>
<ScopeCheck {scope} kind="warehouse" {id} />

<div class="page">
	<header>
		<WarehouseIcon size={15} />
		<h1 class="mono">{id}</h1>
		{#if wh}
			<span class={['chip mono', { off: statusOf(wh) !== 'active' }]}>{statusOf(wh)}</span>
			{#if declaredInGit(wh)}<DeclaredInGit />{/if}
		{/if}
	</header>

	{#if unauthorized}
		<div class="empty">
			<ShieldAlert size={16} />
			<p>
				This stack is governed — <a
					href={resolve(`auth/login?redirect=${encodeURIComponent(page.url.pathname)}`)}>sign in</a
				> to view this warehouse.
			</p>
		</div>
	{:else if denied || missing}
		<!-- A 403 is the catalog keeping existence to itself, so a 404 reads the same: the wording never
		     tells a missing warehouse from a hidden one. -->
		<div class="empty" data-testid="warehouse-not-visible">
			<p>No warehouse {id} that you can see: it does not exist, or you hold no grant on it.</p>
		</div>
	{:else if offline}
		<div class="empty">
			<RefreshCw size={16} />
			<p>Catalog unreachable (HTTP {lastStatus}).</p>
		</div>
	{:else if estate}
		<section>
			<h2>The estate’s own warehouse</h2>
			<p class="mut" data-testid="estate-warehouse">
				It lies on the catalog’s own root and belongs to no project. It has no registry record, so
				it has no bucket, status or lifecycle of its own, and it cannot be deactivated or deleted.
			</p>
		</section>
		{@render namespaceList()}
	{:else if wh === null}
		<div class="empty"><p>Loading…</p></div>
	{:else}
		<section>
			<h2>Registry record</h2>
			<div class="facts mono">
				<!-- The rung ABOVE this one: a project is the top of the hierarchy and its page is
				     `/projects/<p>` (2026-08-03 ruling). -->
				<span>project <Link class="plink" href={projectHref(wh.project)}>{wh.project}</Link></span>
				<span>bucket {wh.bucket}</span>
				<span class="loc">{wh.root_uri}</span>
			</div>
		</section>

		{@render namespaceList()}

		<!-- An undrop changes what the warehouse lists, so the page reads its own listing again. -->
		<WarehouseTrash warehouse={id} onrestored={load} />

		<section>
			<h2>Access</h2>
			{#key id}
				<GrantsPanel kind="warehouse" {id} />
			{/key}
		</section>
	{/if}
</div>

<style>
	.page {
		max-width: 860px;
		margin: 0 auto;
		padding: 56px 20px 40px;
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
	.facts {
		display: flex;
		flex-wrap: wrap;
		gap: 14px;
		font-size: 12px;
		color: var(--muted-foreground);
	}
	.loc {
		color: var(--muted-foreground);
	}
	.facts :global(.plink) {
		color: var(--foreground);
		text-decoration: none;
	}
	.facts :global(.plink:hover) {
		text-decoration: underline;
	}
	.chip {
		background: var(--muted);
		border: 1px solid color-mix(in srgb, var(--success) 45%, var(--border));
		border-radius: var(--radius-sm);
		font-size: 11px;
		padding: 0 7px;
	}
	.chip.off {
		border-color: color-mix(in srgb, var(--warning, #d18b28) 55%, var(--border));
	}
	.list {
		border-collapse: collapse;
		width: 100%;
		font-size: 13px;
	}
	.list th {
		text-align: left;
		color: var(--muted-foreground);
		font-size: 12px;
		font-weight: 500;
		padding: 3px 10px;
		border-bottom: 1px solid var(--border);
	}
	.list td {
		padding: 7px 10px;
		border-bottom: 1px solid color-mix(in srgb, var(--border) 45%, transparent);
	}
	.list tbody tr:hover {
		background: var(--muted);
	}
	.list :global(.row) {
		color: var(--foreground);
		text-decoration: none;
	}
	.list :global(.row:hover) {
		text-decoration: underline;
	}
	.list .count {
		text-align: right;
		color: var(--muted-foreground);
		font-size: 12px;
		font-variant-numeric: tabular-nums;
	}
	.empty {
		display: flex;
		align-items: center;
		gap: 8px;
		color: var(--muted-foreground);
		padding: 32px 0;
	}
</style>
