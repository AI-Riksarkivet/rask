<script lang="ts">
	import Link from '#lib/Link.svelte';
	// A project's latest commits: the newest the catalog's commit feed shows the reader (its widest
	// page, each commit judged per table at the catalog), kept where a table it wrote lies in one of
	// the project's warehouses (every table id opens with its warehouse, ADR 0206). The reader sees
	// only what the feed shows them, so two readers see two different lists.
	import { formatZoned } from '@riksarkivet/ui/utils';
	import * as Alert from '@riksarkivet/ui/alert';
	import * as Empty from '@riksarkivet/ui/empty';
	import { Spinner } from '@riksarkivet/ui/spinner';
	import { Subject } from '#lib/access/identity/index.ts';
	import { warehouseOf } from '#lib/api/identifiers.ts';
	import { RECENT_WINDOW } from '#lib/api/commit-feed.ts';
	import { catalogPath } from '#lib/catalog-trail.ts';
	import { fetchRecentCommits } from '#lib/data/remote/commits.api.ts';
	import { tableHref } from '#lib/scope.ts';

	let {
		project,
		warehouses,
		limit = null,
	}: {
		project: string;
		/** The project's warehouses, as its record names them. */
		warehouses: readonly string[];
		/** How many of the newest to list; null lists every one the feed's page shows. */
		limit?: number | null;
	} = $props();

	const read = fetchRecentCommits(RECENT_WINDOW);
	const answer = $derived(read.current);
	const own = $derived(new Set(warehouses));
	const commits = $derived.by(() => {
		if (!answer?.ok) return null;
		const mine = answer.data.filter((c) => c.tables.some((t) => own.has(warehouseOf(t))));
		return limit === null ? mine : mine.slice(0, limit);
	});
</script>

<div data-testid="project-commits">
	{#if answer !== undefined && !answer.ok}
		<Alert.Root variant="destructive" size="sm" class="text-[0.8125rem]">
			<Alert.Title>
				The commit feed could not be read: {answer.status === 0
					? 'the catalog could not be reached'
					: `HTTP ${answer.status}: ${answer.detail}`}.
			</Alert.Title>
		</Alert.Root>
	{:else if commits === null}
		<Spinner label="Loading commits…" showLabel />
	{:else if commits.length === 0}
		<Empty.Root size="sm" align="start" class="py-1">
			<Empty.Title>
				None of the newest {RECENT_WINDOW} commits you may see wrote a table of this project.
			</Empty.Title>
		</Empty.Root>
	{:else}
		<ul class="flex flex-col gap-2 text-sm">
			{#each commits as commit (commit.seq)}
				<li class="flex flex-col gap-0.5">
					<span class="flex flex-wrap items-baseline gap-x-2">
						<span>{commit.operation.replaceAll('_', ' ')}</span>
						{#each commit.tables.filter((t) => own.has(warehouseOf(t))) as table (table)}
							<Link class="underline-offset-2 hover:underline" href={tableHref(project, table)}
								>{catalogPath(table)}</Link
							>
						{/each}
					</span>
					<span class="text-muted-foreground flex flex-wrap items-center gap-x-2 text-xs">
						{#if commit.at}<span>{formatZoned(commit.at)}</span>{/if}
						<Subject value={commit.author} />
					</span>
				</li>
			{/each}
		</ul>
	{/if}
</div>
