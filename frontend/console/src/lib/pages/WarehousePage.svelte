<script lang="ts">
	import Link from '#lib/Link.svelte';
	// A warehouse's page, under its project (`/projects/<p>/warehouses/<id>`) or, for the estate's own,
	// under `/estate/warehouses/<id>` — the warehouse level of the hierarchy (goal cond 3): the registry record
	// (project, bucket, status, root) + the namespaces directly under it, from the spec's
	// ListNamespaces on the warehouse's own name — the same listing the delete door reads for what the
	// warehouse still holds, so an empty namespace is listed here as it is refused there (#66). The
	// table registry only ENRICHES each namespace with the count of tables in it and beneath it.
	//
	// The estate's own warehouse has no registry record: its record read is a 404 while the root
	// listing names it, and the page says what it is rather than that it is missing.
	import { Warehouse as WarehouseIcon } from '@lucide/svelte';
	import * as Alert from '@riksarkivet/ui/alert';
	import { Badge } from '@riksarkivet/ui/badge';
	import * as Empty from '@riksarkivet/ui/empty';
	import { Spinner } from '@riksarkivet/ui/spinner';
	import * as Table from '@riksarkivet/ui/table';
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
	import ExistingAncestors from './ExistingAncestors.svelte';
	import { markMissing } from './missing-object.svelte.ts';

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
	// While the warehouse is missing or hidden, the shell's breadcrumb links only the ancestors that exist.
	$effect(() => markMissing(scope, 'warehouse', id, denied || missing));
</script>

{#snippet signedOut(what: string)}
	<Alert.Root variant="warning" size="sm" class="text-sm">
		<Alert.Title>
			You are signed out. <a
				class="underline"
				href={resolve(`auth/login?redirect=${encodeURIComponent(page.url.pathname)}`)}>Sign in</a
			>
			to see {what}.
		</Alert.Title>
	</Alert.Root>
{/snippet}

{#snippet namespaceList()}
	<section class="mb-7">
		<h2 class="mb-2 text-sm">Namespaces</h2>
		<p class="text-muted-foreground my-1 max-w-[78ch] text-sm">
			Directly under this warehouse, as the catalog lists them: what a delete of the warehouse would
			have to drop. Each counts the tables you can see in it and in the namespaces beneath it.
		</p>
		{#if bound === null}
			<Alert.Root variant="destructive" size="sm" class="text-sm">
				<Alert.Title>This warehouse’s namespaces could not be listed right now.</Alert.Title>
			</Alert.Root>
		{:else if namespaces.length === 0}
			<Empty.Root size="sm" align="start">
				<Empty.Title>No namespaces in this warehouse that you can see.</Empty.Title>
			</Empty.Root>
		{:else}
			<!-- What the count holds is said once, in its column's heading, and each row prints the number. -->
			<Table.Root class="text-sm" aria-label="Namespaces in this warehouse">
				<Table.Header>
					<Table.Row>
						<Table.Head>namespace</Table.Head>
						<Table.Head class="text-right">tables, nested included</Table.Head>
					</Table.Row>
				</Table.Header>
				<Table.Body>
					{#each namespaces as { ns, count } (ns)}
						<Table.Row>
							<Table.Cell
								><Link
									class="text-foreground font-mono no-underline hover:underline"
									href={namespaceHref(scope, ns)}>{leafSegment(ns)}</Link
								></Table.Cell
							>
							<Table.Cell class="text-muted-foreground text-right tabular-nums">{count}</Table.Cell>
						</Table.Row>
					{/each}
				</Table.Body>
			</Table.Root>
		{/if}
	</section>
{/snippet}

<svelte:head><title>{id} · warehouses · rask</title></svelte:head>
<ScopeCheck {scope} kind="warehouse" {id} />

<div class="min-w-0 px-6 py-6">
	<header class="text-muted-foreground mb-4 flex items-center gap-2">
		<WarehouseIcon size={15} />
		<h1 class="text-foreground font-mono text-xl">{id}</h1>
		{#if wh}
			<Badge variant={statusOf(wh) === 'active' ? 'success' : 'warning'}>{statusOf(wh)}</Badge>
			{#if declaredInGit(wh)}<DeclaredInGit />{/if}
		{/if}
	</header>

	{#if unauthorized}
		{@render signedOut('this warehouse')}
	{:else if denied || missing}
		<!-- A 403 is the catalog keeping existence to itself, so a 404 reads the same: the wording never
		     tells a missing warehouse from a hidden one. -->
		<Empty.Root size="sm" align="start" data-testid="warehouse-not-visible">
			<Empty.Title
				>No warehouse {id} that you can see: it does not exist, or you hold no grant on it.</Empty.Title
			>
			<Empty.Content><ExistingAncestors {scope} kind="warehouse" {id} /></Empty.Content>
		</Empty.Root>
	{:else if offline}
		<Alert.Root variant="destructive" size="sm" class="text-sm">
			<Alert.Title>The catalog could not be reached (HTTP {lastStatus}).</Alert.Title>
		</Alert.Root>
	{:else if estate}
		<section class="mb-7">
			<h2 class="mb-2 text-sm">The estate’s own warehouse</h2>
			<p class="text-muted-foreground my-1 max-w-[78ch] text-sm" data-testid="estate-warehouse">
				It lies on the catalog’s own root and belongs to no project. It has no entry of its own, so
				it has no bucket, status or lifecycle, and it cannot be deactivated or deleted.
			</p>
		</section>
		{@render namespaceList()}
	{:else if wh === null}
		<Spinner label="Reading the warehouse…" showLabel />
	{:else}
		<section class="mb-7">
			<h2 class="mb-2 text-sm">Details</h2>
			<div class="text-muted-foreground flex flex-wrap gap-3.5 font-mono text-sm">
				<!-- The level ABOVE this one: a project is the top of the hierarchy and its page is
				     `/projects/<p>` (2026-08-03 ruling). -->
				<span
					>project <Link
						class="text-foreground no-underline hover:underline"
						href={projectHref(wh.project)}>{wh.project}</Link
					></span
				>
				<span>bucket {wh.bucket}</span>
				<span>{wh.root_uri}</span>
			</div>
		</section>

		{@render namespaceList()}

		<!-- An undrop changes what the warehouse lists, so the page reads its own listing again. -->
		<WarehouseTrash warehouse={id} onrestored={load} />

		<section class="mb-7">
			<h2 class="mb-2 text-sm">Access</h2>
			{#key id}
				<GrantsPanel kind="warehouse" {id} />
			{/key}
		</section>
	{/if}
</div>
