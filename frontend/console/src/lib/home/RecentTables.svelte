<script lang="ts">
	// The tables that the newest commits the reader may see changed, each with its last change.
	import { formatZoned } from '@ui-kit/core/utils';
	import * as Alert from '@ui-kit/core/alert';
	import { Spinner } from '@ui-kit/core/spinner';
	import * as Table from '@ui-kit/core/table';
	import { Subject } from '#lib/access/identity/index.ts';
	import { RECENT_WINDOW } from '#lib/api/commit-feed.ts';
	import { RECENT_TABLES, recentTables } from './recent.ts';
	import { warehouseOf } from '#lib/api/identifiers.ts';
	import { catalogPath } from '#lib/catalog-trail.ts';
	import Link from '#lib/Link.svelte';
	import { failedInWords } from '#lib/failed-in-words.ts';
	import { fetchRecentCommits } from '#lib/data/remote/commits.api.ts';
	import { fetchWarehouses } from '#lib/data/remote/warehouses.api.ts';
	import { tableHref } from '#lib/scope.ts';
	import NothingHere from '#lib/NothingHere.svelte';
	import { capitalised } from '#lib/capitalised.ts';

	const commitsRead = fetchRecentCommits(RECENT_WINDOW);
	const warehousesRead = fetchWarehouses();
	const commits = $derived(commitsRead.current);
	const warehouses = $derived(warehousesRead.current);

	const recent = $derived(commits?.ok ? recentTables(commits.data) : null);

	/** The table's project, or `null` for the estate's own. It is also `null` when the reader cannot list the warehouse;
	 *  the estate page then moves on to the right project. */
	function scopeOf(table: string): string | null {
		const wh = warehouseOf(table);
		return warehouses?.ok ? (warehouses.data.find((w) => w.id === wh)?.project ?? null) : null;
	}
</script>

<section aria-labelledby="recent-heading" data-testid="recent-tables">
	<h2 id="recent-heading" class="mb-2 text-base">Recently changed tables</h2>
	{#if commits !== undefined && !commits.ok}
		<Alert.Root variant="destructive" size="sm" class="text-sm">
			<Alert.Title>The latest commits could not be read: {failedInWords(commits)}.</Alert.Title>
		</Alert.Root>
	{:else if recent === null}
		<Spinner label="Reading the latest commits…" showLabel />
	{:else if recent.length === 0}
		<NothingHere>None of the newest {RECENT_WINDOW} commits wrote a table you may see.</NothingHere>
	{:else}
		<p class="text-muted-foreground mb-2 text-sm" data-testid="recent-bound">
			The {RECENT_TABLES} most recently changed among the tables you may see that the estate's newest
			{RECENT_WINDOW}
			commits wrote.
		</p>
		<Table.Root class="text-sm" aria-label="Recently changed tables">
			<Table.Header>
				<Table.Row>
					<Table.Head>Table</Table.Head>
					<Table.Head>Change</Table.Head>
					<Table.Head>By</Table.Head>
					<Table.Head class="text-right">When</Table.Head>
				</Table.Row>
			</Table.Header>
			<Table.Body>
				{#each recent as { table, commit, ended } (table)}
					<Table.Row>
						<Table.Cell>
							{#if ended}{catalogPath(table)}{:else}<Link
									class="underline underline-offset-2"
									href={tableHref(scopeOf(table), table)}>{catalogPath(table)}</Link
								>{/if}
						</Table.Cell>
						<Table.Cell>{capitalised(commit.operation.replaceAll('_', ' '))}</Table.Cell>
						<Table.Cell>
							{#if commit.author}<Subject value={commit.author} />{:else}<span
									class="text-muted-foreground">not recorded</span
								>{/if}
						</Table.Cell>
						<Table.Cell class="text-right tabular-nums"
							>{commit.at ? formatZoned(commit.at) : '—'}</Table.Cell
						>
					</Table.Row>
				{/each}
			</Table.Body>
		</Table.Root>
	{/if}
</section>
