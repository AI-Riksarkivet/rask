<script lang="ts">
	// The commit log's table (#113): the design system's DataTable over tanstack, one row per version,
	// with sorting and a real page size, which are this view's own state. It renders the rows it is
	// handed (already filtered) and reports a row's selection up; the log owns which commit is selected.
	import { ChevronDown, ChevronRight } from '@lucide/svelte';
	import { Badge } from '@riksarkivet/ui/badge';
	import { Button } from '@riksarkivet/ui/button';
	import {
		createSvelteTable,
		DataTable,
		DataTableHeaderButton,
		getCoreRowModel,
		getPaginationRowModel,
		getSortedRowModel,
		renderComponent,
		renderSnippet,
		type ColumnDef,
		type PaginationState,
		type SortingState,
	} from '@riksarkivet/ui/data-table';
	import { Subject } from '#lib/access/identity/index.ts';
	import type { BadgeVariant } from '@riksarkivet/ui/badge';
	import { formatZoned } from '@riksarkivet/ui/utils';
	import { opTone, type LogRow } from './history';

	let {
		rows,
		empty,
		loading,
		currentVersion,
		selectedVersion,
		onselect,
		summary,
	}: {
		/** The rows to show, after the log's filters. */
		rows: LogRow[];
		/** Whether the table has no version at all (rather than none matching the filters). */
		empty: boolean;
		loading: boolean;
		currentVersion: number | null;
		selectedVersion: number | null;
		onselect: (version: number) => void;
		/** The footer line: how many commits are shown of how many read. */
		summary: string;
	} = $props();

	let sorting = $state<SortingState>([]);
	let pagination = $state<PaginationState>({ pageIndex: 0, pageSize: 25 });

	const columns: ColumnDef<LogRow>[] = [
		{
			id: 'version',
			accessorKey: 'version',
			header: ({ column }) =>
				renderComponent(DataTableHeaderButton, {
					label: 'Version',
					sorted: column.getIsSorted(),
					onclick: column.getToggleSortingHandler(),
				}),
			cell: ({ row }) => renderSnippet(versionCell, row.original),
			meta: { headerClass: 'w-20' },
		},
		{
			id: 'operation',
			accessorFn: (r) => r.operation ?? '',
			header: 'Operation',
			cell: ({ row }) => renderSnippet(operationCell, row.original),
			meta: { headerClass: 'w-28' },
		},
		{
			id: 'change',
			header: 'What changed',
			cell: ({ row }) => renderSnippet(changeCell, row.original),
		},
		{
			// Who committed it and the job that wrote it, as the log's own row carries them: nothing is
			// asked per row.
			id: 'author',
			accessorFn: (r) => r.author ?? '',
			header: 'Author',
			cell: ({ row }) => renderSnippet(authorCell, row.original),
			meta: { headerClass: 'w-40' },
		},
		{
			id: 'run',
			accessorFn: (r) => r.job ?? '',
			header: 'Job',
			cell: ({ row }) => renderSnippet(jobCell, row.original),
			meta: { headerClass: 'w-32' },
		},
		{
			id: 'when',
			accessorFn: (r) => r.committed ?? 0,
			header: ({ column }) =>
				renderComponent(DataTableHeaderButton, {
					label: 'When',
					sorted: column.getIsSorted(),
					onclick: column.getToggleSortingHandler(),
				}),
			cell: ({ row }) => renderSnippet(whenCell, row.original),
			meta: { headerClass: 'w-36' },
		},
		{
			id: 'actions',
			header: '',
			cell: ({ row }) => renderSnippet(actionsCell, row.original),
			meta: { headerClass: 'w-16' },
		},
	];

	const logTable = createSvelteTable({
		get data() {
			return rows;
		},
		columns,
		state: {
			get sorting() {
				return sorting;
			},
			get pagination() {
				return pagination;
			},
		},
		onSortingChange: (u) => (sorting = typeof u === 'function' ? u(sorting) : u),
		onPaginationChange: (u) => (pagination = typeof u === 'function' ? u(pagination) : u),
		getCoreRowModel: getCoreRowModel(),
		getSortedRowModel: getSortedRowModel(),
		getPaginationRowModel: getPaginationRowModel(),
	});

	// Each kind of operation in a tone of the design system's badge, so the log reads in every theme and mode.
	const TONE: Record<string, BadgeVariant> = {
		append: 'success',
		delete: 'destructive',
		rewrite: 'warning',
		schema: 'default',
		index: 'outline',
		restore: 'outline',
		unknown: 'secondary',
	};
</script>

{#snippet versionCell(row: LogRow)}
	<span class="inline-flex flex-wrap items-center gap-1">
		<span class="font-mono">v{row.version}</span>
		{#if row.version === currentVersion}<Badge variant="success">latest</Badge>{/if}
		{#each row.refs as name (name)}
			<Badge variant="warning" class="font-mono normal-case"
				><span class="sr-only">tag </span>{name}</Badge
			>
		{/each}
		{#if row.schemaChange}
			<Badge variant="outline">schema</Badge>
		{/if}
	</span>
{/snippet}

{#snippet operationCell(row: LogRow)}
	{#if row.operation}
		<Badge variant={TONE[opTone(row.operation)]}>{row.operation}</Badge>
	{:else}
		<span class="text-muted-foreground"
			>—<span class="sr-only"> the transaction file of this version could not be read</span></span
		>
	{/if}
{/snippet}

{#snippet changeCell(row: LogRow)}
	{#if row.change.length > 0}
		<!-- The log stays scannable only if no cell can stretch the table: a long predicate is one unbroken string, so
		     the cell is capped and cut, the whole text in its title and, uncut, in the commit panel below. -->
		<span
			class="inline-block max-w-[20ch] truncate align-bottom text-[0.8125rem]"
			title={row.change.map((b) => b.text).join(' · ')}
		>
			{#each row.change as bit, i (i)}
				{#if i > 0}<span class="text-muted-foreground px-0.5">·</span>{/if}
				<span class={[bit.mono && 'font-mono']}>{bit.text}</span>
			{/each}
		</span>
	{:else if row.operation === 'Restore'}
		<span class="text-muted-foreground">the version restored is not recorded</span>
	{:else}
		<span class="text-muted-foreground">—</span>
	{/if}
{/snippet}

{#snippet authorCell(row: LogRow)}
	{#if row.author}
		<span data-testid="commit-author"><Subject value={row.author} truncate /></span>
	{:else}
		<span class="text-muted-foreground" data-testid="commit-author">—</span>
	{/if}
{/snippet}

{#snippet jobCell(row: LogRow)}
	<span
		class={row.job ? 'font-mono' : 'text-muted-foreground'}
		title={[row.jobNamespace, row.runId ? `run ${row.runId}` : null].filter(Boolean).join(' · ') ||
			undefined}
		data-testid="run-job">{row.job ?? '—'}</span
	>
{/snippet}

{#snippet whenCell(row: LogRow)}
	{#if row.committed != null}
		<span class="font-mono text-[0.8125rem] whitespace-nowrap">{formatZoned(row.committed)}</span>
	{:else if row.naive}
		<!-- The wire's own string, verbatim: it carries no offset, so this view will not pretend to know
		     which zone it is in by reformatting it. -->
		<span class="font-mono text-[0.8125rem]"
			>{row.naive}<span class="text-muted-foreground"> (no time zone given)</span></span
		>
	{:else}
		<span class="text-muted-foreground">—</span>
	{/if}
{/snippet}

{#snippet actionsCell(row: LogRow)}
	<!-- A chevron, not the word "details": five columns of real content already fill the card, and the
	     word cost more width than the whole actions column is worth. The accessible name still says what it
	     opens, and the row itself is clickable. -->
	{@const Chevron = selectedVersion === row.version ? ChevronDown : ChevronRight}
	<Button
		variant="ghost"
		size="icon-xs"
		aria-label="Details of v{row.version}"
		aria-expanded={selectedVersion === row.version}
		onclick={() => onselect(row.version)}
	>
		<Chevron size={13} />
	</Button>
{/snippet}

<div data-testid="commit-log">
	<DataTable
		table={logTable}
		{loading}
		emptyMessage={empty
			? 'No versions — the commit log listed none.'
			: 'No commits match this filter.'}
		onrowclick={(row) => onselect(row.version)}
		rowLabel={(row) => `Show version ${row.version}`}
	>
		{#snippet footer()}
			<span class="text-muted-foreground text-[0.8125rem]">{summary}</span>
		{/snippet}
	</DataTable>
</div>
