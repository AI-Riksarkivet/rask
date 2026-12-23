<script lang="ts">
	// The tables that the newest commits the reader may see changed, each with its last change.
	import { Spinner } from '@ui-kit/core/spinner';

	import { leafSegment, parentNamespace, warehouseOf } from '#lib/api/identifiers.ts';
	import { catalogPath } from '#lib/catalog-trail.ts';
	import { operationWords } from '#lib/data/commit-words.ts';
	import { fetchWarehouses } from '#lib/data/remote/warehouses.api.ts';
	import { KIND_ICONS } from '#lib/kind-icons.ts';
	import Link from '#lib/Link.svelte';
	import Moment from '#lib/Moment.svelte';
	import NothingHere from '#lib/NothingHere.svelte';

	import ReadFailed from '#lib/ReadFailed.svelte';
	import { principalLabel } from '#lib/remote/principal-names.svelte.ts';
	import { tableHref } from '#lib/scope.ts';
	import { RecentTablesRead } from './recent-tables.svelte.ts';

	const read = new RecentTablesRead();
	const warehousesRead = fetchWarehouses();
	const warehouses = $derived(warehousesRead.current);

	/** The table's project, or `null` for the estate's own. It is also `null` when the reader cannot list the warehouse;
	 *  the estate page then moves on to the right project. */
	function scopeOf(table: string): string | null {
		const wh = warehouseOf(table);
		return warehouses?.ok ? (warehouses.data.find((w) => w.id === wh)?.project ?? null) : null;
	}
</script>

<section aria-labelledby="recent-heading" data-testid="recent-tables">
	<h2 id="recent-heading" class="mb-2 text-base">Recently changed tables</h2>
	{#if read.commits !== undefined && !read.commits.ok}
		<ReadFailed what="The latest commits" failure={read.commits} onretry={() => read.retry()} />
	{:else if read.passes === null}
		<Spinner label="Reading the latest commits…" showLabel />
	{:else if read.passes.length === 0}
		<NothingHere>No table that you can see is among those that changed last.</NothingHere>
	{:else}
		<ul class="m-0 list-none p-0 text-sm" aria-label="Recently changed tables">
			{#each read.passes as { table, commit } (table)}
				{@const author = commit.author === null ? null : principalLabel(commit.author)}
				<li class="border-border/50 flex items-start gap-3 border-b py-2">
					<KIND_ICONS.table
						size={14}
						class="text-muted-foreground mt-0.75 shrink-0"
						aria-hidden="true"
					/>
					<div class="flex min-w-0 flex-1 flex-col">
						<div class="flex min-w-0 flex-wrap items-baseline gap-x-2">
							<Link
								class="font-medium [overflow-wrap:anywhere] underline underline-offset-2"
								href={tableHref(scopeOf(table), table)}>{leafSegment(table)}</Link
							>
							<span class="text-muted-foreground text-xs [overflow-wrap:anywhere]"
								>{catalogPath(parentNamespace(table))}</span
							>
						</div>
						<p class="text-muted-foreground m-0 [overflow-wrap:anywhere]">
							{operationWords(commit.operation)}
							{#if author}by <span class="text-foreground" title={author.title}>{author.text}</span
								>{/if}
						</p>
					</div>
					{#if commit.at}
						<span class="text-muted-foreground shrink-0"><Moment at={commit.at} /></span>
					{/if}
				</li>
			{/each}
		</ul>
	{/if}
</section>
