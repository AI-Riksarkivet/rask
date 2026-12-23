<script lang="ts">
	import Link from '#lib/Link.svelte';
	// A warehouse's page. `scope` is its project, or null for the estate's own warehouse, which has no record.
	import { Warehouse as WarehouseIcon } from '@lucide/svelte';
	import * as Alert from '@ui-kit/core/alert';
	import { Badge } from '@ui-kit/core/badge';
	import * as Empty from '@ui-kit/core/empty';
	import { Spinner } from '@ui-kit/core/spinner';
	import * as Table from '@ui-kit/core/table';
	import { resolve } from '$app/paths';
	import { page } from '$app/state';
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
	import DeactivatedWarehouse from './DeactivatedWarehouse.svelte';
	import ScopeCheck from './ScopeCheck.svelte';
	import ExistingAncestors from './ExistingAncestors.svelte';
	import { markMissing } from './missing-object.svelte.ts';

	let { scope, id }: { scope: Scope; id: string } = $props();

	const reads = $derived({
		wh: fetchWarehouse(id),
		ns: fetchWarehouseNamespaces(id),
		tables: fetchTables({ warehouse: id }),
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
	/** `null` when the listing failed. */
	const bound = $derived(settled && nsRes?.ok ? [...nsRes.data.namespaces].sort() : null);
	const tables = $derived(settled && tRes?.ok ? tRes.data.tables.map((t) => t.name) : null);
	// The estate's own warehouse is one that is served but not registered. A missing record alone does not tell it.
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

	/** Calling a read sends it again. */
	function load(): void {
		fetchWarehouse(id);
		fetchWarehouseNamespaces(id);
		fetchTables({ warehouse: id });
		fetchServedWarehouses();
	}

	// Each namespace with the number of tables in it and in the namespaces beneath it, `null` when the tables could not be read.
	const namespaces = $derived.by(() => {
		if (bound === null) return [];
		return bound.map((ns) => {
			const prefix = childId(ns, '');
			return { ns, count: tables?.filter((t) => t.startsWith(prefix)).length ?? null };
		});
	});

	const deactivated = $derived(wh?.status === 'deactivated');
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
							<Table.Cell class="text-muted-foreground text-right tabular-nums"
								>{count ?? 'not read'}</Table.Cell
							>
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
			<Badge variant={deactivated ? 'warning' : 'success'}>{wh.status}</Badge>
			{#if declaredInGit(wh)}<DeclaredInGit />{/if}
		{/if}
	</header>

	{#if unauthorized}
		{@render signedOut('this warehouse')}
	{:else if denied || missing}
		<!-- The same words for a hidden and a missing warehouse, so that they do not tell that one exists. -->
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

		{#if deactivated}
			<DeactivatedWarehouse warehouse={id} />
		{:else}
			{@render namespaceList()}
		{/if}

		<WarehouseTrash warehouse={id} {deactivated} onrestored={load} />

		<section class="mb-7">
			<h2 class="mb-2 text-sm">Access</h2>
			{#key id}
				<GrantsPanel kind="warehouse" {id} />
			{/key}
		</section>
	{/if}
</div>
