<script lang="ts">
	import Link from '#lib/Link.svelte';
	// Find a namespace or a table of the project by name. It searches the listings the reader is already
	// answered — the tables the catalog lists for them and each of the project's warehouses' namespaces —
	// and asks no door of its own, so it finds exactly what the reader may see. A namespace that holds a
	// table is found through the table's path too, nested ones included.
	import { Search } from '@lucide/svelte';
	import { Input } from '@riksarkivet/ui/input';
	import * as Alert from '@riksarkivet/ui/alert';
	import * as Empty from '@riksarkivet/ui/empty';
	import { Spinner } from '@riksarkivet/ui/spinner';
	import { warehouseOf } from '#lib/api/identifiers.ts';
	import { catalogPath } from '#lib/catalog-trail.ts';
	import { fetchTables } from '#lib/data/remote/catalog.api.ts';
	import { fetchWarehouseNamespaces } from '#lib/data/remote/warehouses.api.ts';
	import { namespaceHref, tableHref } from '#lib/scope.ts';
	import { DELIMITER } from '#lib/api/identifiers.ts';

	let { project, warehouses }: { project: string; warehouses: readonly string[] } = $props();

	/** How many matches are listed; the rest are counted. */
	const SHOWN = 20;

	let term = $state('');
	const needle = $derived(term.trim().toLowerCase());

	// Read once the reader types: an Overview no one searches costs nothing.
	const tablesRead = $derived(needle ? fetchTables() : null);
	const listings = $derived(needle ? warehouses.map((w) => fetchWarehouseNamespaces(w)) : []);

	type Hit = { kind: 'namespace' | 'table'; id: string };
	const own = $derived(new Set(warehouses));
	const hits = $derived.by((): Hit[] | null => {
		if (!needle) return null;
		const answered = tablesRead?.current;
		if (answered === undefined) return null;
		const tables = answered.ok ? answered.data.tables.filter((t) => own.has(warehouseOf(t))) : [];
		const namespaces = new Set<string>();
		for (const listing of listings) {
			const res = listing.current;
			if (res?.ok) for (const ns of res.data.namespaces) namespaces.add(ns);
		}
		// Every namespace on a table's path: a table's id names each one above it.
		for (const t of tables) {
			const segments = t.split(DELIMITER);
			for (let n = 2; n < segments.length; n++)
				namespaces.add(segments.slice(0, n).join(DELIMITER));
		}
		const matches = (id: string) => catalogPath(id).toLowerCase().includes(needle);
		return [
			...[...namespaces]
				.filter(matches)
				.sort()
				.map((id): Hit => ({ kind: 'namespace', id })),
			...tables
				.filter(matches)
				.sort()
				.map((id): Hit => ({ kind: 'table', id })),
		];
	});
	const failed = $derived(tablesRead?.current?.ok === false);
</script>

<section class="flex flex-col gap-2" aria-labelledby="project-search">
	<h2 id="project-search" class="text-sm">Find a namespace or table</h2>
	<label class="relative block max-w-md">
		<span class="sr-only">Search this project’s namespaces and tables by name</span>
		<Search
			class="text-muted-foreground pointer-events-none absolute top-1/2 left-2.5 size-4 -translate-y-1/2"
			aria-hidden="true"
		/>
		<Input type="search" class="pl-8" placeholder="Search by name…" bind:value={term} />
	</label>
	{#if hits === null && needle}
		<Spinner label="Searching…" showLabel />
	{:else if hits !== null}
		{#if failed}
			<Alert.Root variant="warning" size="sm" class="text-[0.8125rem]">
				<Alert.Title>The tables could not be read, so only namespaces are searched.</Alert.Title>
			</Alert.Root>
		{/if}
		{#if hits.length === 0}
			<Empty.Root size="sm" align="start" class="py-1">
				<Empty.Title>
					No namespace or table you can see in {project} has “{term.trim()}” in its name.
				</Empty.Title>
			</Empty.Root>
		{:else}
			<ul class="flex flex-col gap-1 text-sm" data-testid="project-search-results">
				{#each hits.slice(0, SHOWN) as hit (`${hit.kind}:${hit.id}`)}
					<li class="flex items-baseline gap-2">
						<span class="text-muted-foreground w-20 shrink-0 text-[0.8125rem]">{hit.kind}</span>
						<Link
							class="font-mono underline-offset-2 hover:underline"
							href={hit.kind === 'table'
								? tableHref(project, hit.id)
								: namespaceHref(project, hit.id)}>{catalogPath(hit.id)}</Link
						>
					</li>
				{/each}
			</ul>
			{#if hits.length > SHOWN}
				<p class="text-muted-foreground text-[0.8125rem]">
					and {hits.length - SHOWN} more: type more of the name.
				</p>
			{/if}
		{/if}
	{/if}
</section>
