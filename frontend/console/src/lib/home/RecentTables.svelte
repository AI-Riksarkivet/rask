<script lang="ts">
	// The reader's recent tables: the tables the newest commits they may see wrote, newest first, each
	// once, with what its newest commit did, who made it and when. It reads the catalog's commit feed
	// (its widest page, each commit judged per table at the catalog), so it hides nothing the reader may
	// see and shows nothing they may not; two readers see two different lists. Nothing is kept in the
	// browser: a table opened here and not written lately is not "recent". Each commit names its author
	// through the principal names door, as the commit log does.
	import { formatZoned } from '@riksarkivet/ui/utils';
	import * as Alert from '@riksarkivet/ui/alert';
	import * as Empty from '@riksarkivet/ui/empty';
	import { Spinner } from '@riksarkivet/ui/spinner';
	import * as Table from '@riksarkivet/ui/table';
	import { Subject } from '#lib/access/identity/index.ts';
	import { RECENT_WINDOW } from '#lib/api/commit-feed.ts';
	import { RECENT_TABLES, recentTables } from './recent.ts';
	import { warehouseOf } from '#lib/api/identifiers.ts';
	import { catalogPath } from '#lib/catalog-trail.ts';
	import Link from '#lib/Link.svelte';
	import { failedInWords } from '#lib/projects.ts';
	import { fetchRecentCommits } from '#lib/data/remote/commits.api.ts';
	import { fetchWarehouses } from '#lib/data/remote/warehouses.api.ts';
	import { tableHref } from '#lib/scope.ts';

	const commitsRead = fetchRecentCommits(RECENT_WINDOW);
	const warehousesRead = fetchWarehouses();
	const commits = $derived(commitsRead.current);
	const warehouses = $derived(warehousesRead.current);

	/** Each table once, with the newest commit that wrote it. */
	const recent = $derived(commits?.ok ? recentTables(commits.data) : null);

	/** The project a table's page is under: its warehouse's, as the registry names it; `null` for the
	 *  estate's own. A table whose warehouse the reader cannot list is sent to the estate path, whose
	 *  page moves it to its project once it reads one. */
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
		<Empty.Root size="sm" align="start">
			<Empty.Title
				>None of the newest {RECENT_WINDOW} commits wrote a table you may see.</Empty.Title
			>
		</Empty.Root>
	{:else}
		<p class="text-muted-foreground mb-2 text-sm" data-testid="recent-bound">
			The {RECENT_TABLES} most recently changed among the tables you may see that the estate's newest
			{RECENT_WINDOW}
			commits wrote.
		</p>
		<Table.Root class="text-sm" aria-label="Recently changed tables">
			<Table.Header>
				<Table.Row>
					<Table.Head>table</Table.Head>
					<Table.Head>change</Table.Head>
					<Table.Head>by</Table.Head>
					<Table.Head class="text-right">when</Table.Head>
				</Table.Row>
			</Table.Header>
			<Table.Body>
				{#each recent as { table, commit, ended } (table)}
					<Table.Row>
						<Table.Cell>
							<!-- A table its newest change ended has no page to open: its name is said, not linked. -->
							{#if ended}<span class="font-mono">{catalogPath(table)}</span>{:else}<Link
									class="font-mono"
									href={tableHref(scopeOf(table), table)}>{catalogPath(table)}</Link
								>{/if}
						</Table.Cell>
						<Table.Cell>{commit.operation.replaceAll('_', ' ')}</Table.Cell>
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
