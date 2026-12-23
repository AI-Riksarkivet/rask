<script lang="ts">
	import Link from '#lib/Link.svelte';
	// A project's latest commits: those of the feed's newest page that wrote a table in one of its
	// warehouses. The catalog shows each reader only the commits on tables they may see.
	import { formatZoned } from '@ui-kit/core/utils';
	import * as Alert from '@ui-kit/core/alert';
	import { Spinner } from '@ui-kit/core/spinner';
	import { Subject } from '#lib/access/identity/index.ts';
	import { warehouseOf } from '#lib/api/identifiers.ts';
	import { RECENT_WINDOW } from '#lib/api/commit-feed.ts';
	import { catalogPath } from '#lib/catalog-trail.ts';
	import { fetchRecentCommits } from '#lib/data/remote/commits.api.ts';
	import { tableHref } from '#lib/scope.ts';
	import NothingHere from '#lib/NothingHere.svelte';

	let {
		project,
		warehouses,
		limit = null,
	}: {
		project: string;
		warehouses: readonly string[];
		/** How many to list; null lists all. */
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
		<Alert.Root variant="destructive" size="sm" class="text-sm">
			<Alert.Title>
				The commit feed could not be read: {answer.status === 0
					? 'the catalog could not be reached'
					: `HTTP ${answer.status}: ${answer.detail}`}.
			</Alert.Title>
		</Alert.Root>
	{:else if commits === null}
		<Spinner label="Loading commits…" showLabel />
	{:else if commits.length === 0}
		<NothingHere>
			None of the newest {RECENT_WINDOW} commits you may see wrote a table of this project.
		</NothingHere>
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
