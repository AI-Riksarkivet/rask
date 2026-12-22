<script lang="ts">
	import Link from '#lib/Link.svelte';
	// Finds a project's namespaces and tables by name in the catalog's own search and in its listings. An
	// empty namespace below a warehouse's first level is not found: no listing names it.
	import { Search } from '@lucide/svelte';
	import { Input } from '@ui-kit/core/input';
	import * as Alert from '@ui-kit/core/alert';
	import * as Empty from '@ui-kit/core/empty';
	import { Spinner } from '@ui-kit/core/spinner';
	import { catalogPath } from '#lib/catalog-trail.ts';
	import { fetchTables } from '#lib/data/remote/catalog.api.ts';
	import { fetchWarehouseNamespaces } from '#lib/data/remote/warehouses.api.ts';
	import { namespaceHref, tableHref } from '#lib/scope.ts';
	import { joinTables } from '#lib/data/warehouse-lists.ts';
	import { SettledText } from '#lib/settled-text.svelte.ts';
	import { DELIMITER } from '#lib/api/identifiers.ts';

	let { project, warehouses }: { project: string; warehouses: readonly string[] } = $props();

	/** How many matches are listed. */
	const SHOWN = 20;

	/** How many matching tables are read from each warehouse. */
	const READ = 100;

	const text = new SettledText();
	// A path is shown with `›` between its names, and an id holds the delimiter there.
	const needle = $derived(text.settled.toLowerCase().replace(/\s*›\s*/g, DELIMITER));

	const tableReads = $derived(
		needle
			? warehouses.map((warehouse) => fetchTables({ warehouse, q: needle, enough: READ }))
			: [],
	);
	const found = $derived(joinTables(tableReads.map((read) => read.current)));
	const listings = $derived(needle ? warehouses.map((w) => fetchWarehouseNamespaces(w)) : []);

	type Hit = { kind: 'namespace' | 'table'; id: string };
	const hits = $derived.by((): Hit[] | null => {
		if (!needle) return null;
		if (found === undefined) return null;
		const tables = found.ok ? found.data.tables.map((t) => t.name) : [];
		const namespaces = new Set<string>();
		for (const listing of listings) {
			const res = listing.current;
			if (res?.ok) for (const ns of res.data.namespaces) namespaces.add(ns);
		}
		// The namespaces on a table's path, nested ones included.
		for (const t of tables) {
			const segments = t.split(DELIMITER);
			for (let n = 2; n < segments.length; n++)
				namespaces.add(segments.slice(0, n).join(DELIMITER));
		}
		return [
			...[...namespaces]
				.filter((id) => id.toLowerCase().includes(needle))
				.sort()
				.map((id): Hit => ({ kind: 'namespace', id })),
			// The catalog matched these, a uuid included.
			...tables.sort().map((id): Hit => ({ kind: 'table', id })),
		];
	});
	const failed = $derived(found?.ok === false);
	const more = $derived(found?.ok === true && found.data.more);
	const searching = $derived(text.typed.trim() !== '' && (!text.current || hits === null));
</script>

<section class="flex flex-col gap-2" aria-labelledby="project-search">
	<h2 id="project-search" class="text-sm">Find a namespace or table</h2>
	<label class="relative block max-w-md">
		<span class="sr-only">Search this project’s namespaces and tables by name</span>
		<Search
			class="text-muted-foreground pointer-events-none absolute top-1/2 left-2.5 size-4 -translate-y-1/2"
			aria-hidden="true"
		/>
		<Input
			type="search"
			class="pl-8"
			placeholder="Search by name…"
			bind:value={() => text.typed, (next) => text.type(next)}
		/>
	</label>
	{#if searching}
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
					No namespace or table you can see in {project} has “{text.settled}” in its name.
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
					and {more ? 'at least ' : ''}{hits.length - SHOWN} more: type more of the name.
				</p>
			{/if}
		{/if}
	{/if}
</section>
