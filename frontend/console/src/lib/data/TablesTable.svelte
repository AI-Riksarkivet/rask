<script lang="ts">
	// Tables, a row each, with their rows, size, last change and labels. A row opens the table's page.
	//
	// No listing holds a table's figures, so they are read per table, for the page shown. A sort by one of them reads up to
	// `FIGURE_SORT_LIMIT` tables, and a table whose figures are not read sorts last.
	import type { Snippet } from 'svelte';
	import { untrack } from 'svelte';
	import { SvelteMap } from 'svelte/reactivity';
	import { goto } from '$app/navigation';
	import {
		DataTable,
		renderSnippet,
		sortableHeader,
		type ColumnDef,
	} from '@ui-kit/core/data-table';
	import { Badge } from '@ui-kit/core/badge';
	import { Skeleton } from '@ui-kit/core/skeleton';
	import { Spinner } from '@ui-kit/core/spinner';
	import { formatBytes } from '@ui-kit/core/utils';

	import { leafSegment, parentNamespace, warehouseOf } from '#lib/api/identifiers.ts';
	import { catalogPath, pathInWarehouse } from '#lib/catalog-trail.ts';
	import Link from '#lib/Link.svelte';
	import { fadeEdges } from '#lib/list/fade-edges.ts';
	import FilterMenu from '#lib/list/FilterMenu.svelte';
	import ListBar from '#lib/list/ListBar.svelte';
	import { listTable } from '#lib/list/list-table.svelte.ts';
	import type { ListView } from '#lib/list/list-view.svelte.ts';
	import { plainClicksOnly } from '#lib/list/plain-clicks.ts';
	import { commitTick, liveRead } from '#lib/live/tick.svelte.ts';
	import Moment from '#lib/Moment.svelte';
	import { figure } from '#lib/plural.ts';
	import { namespaceHref, tableHref, type Scope } from '#lib/scope.ts';
	import type { LabelIndexRead } from './label-index.svelte.ts';
	import { labelFilter, labelsInWords } from './label-filter.ts';
	import LabelChips from './LabelChips.svelte';
	import LabelIndexNotice from './LabelIndexNotice.svelte';
	import { labelChips, type Attachments, type Labels } from './labels.ts';
	import type { FoundTable } from './remote/catalog.api.ts';
	import { fetchTableFigures } from './remote/table-figures.api.ts';

	let {
		tables,
		more = false,
		view,
		labels,
		projectOf,
		columns: extra = [],
		found = false,
		refreshing,
		none,
		beside = undefined,
		hrefOf = tableHref,
	}: {
		/** `null` until they are read. */
		tables: readonly FoundTable[] | null;
		/** Whether the catalog may have others than these. */
		more?: boolean;
		view: ListView;
		labels: LabelIndexRead;
		/** The project of a table; `null` where it is in none, or in one the reader cannot see. */
		projectOf: (table: string) => Scope;
		/** The columns that tell the tables of one list apart. */
		columns?: readonly ('project' | 'namespace')[];
		/** Whether the search and the label were the catalog's, so that every table here answers them. */
		found?: boolean;
		refreshing: boolean;
		/** What an empty list says where nothing narrows it. */
		none: string;
		/** Beside the count. */
		beside?: Snippet;
		/** Where a row leads; the table's own page unless given. */
		hrefOf?: (scope: Scope, table: string) => string;
	} = $props();

	/** Those asked for since the last commit. */
	const figures = new SvelteMap<string, ReturnType<typeof fetchTableFigures>>();

	function askFigures(ids: readonly string[]): void {
		untrack(() => {
			for (const id of ids) if (!figures.has(id)) figures.set(id, fetchTableFigures(id));
		});
	}

	let opened = false;
	// A commit may have changed any table.
	liveRead(commitTick, () => {
		if (opened) {
			figures.clear();
			askFigures(wanted);
		}
		opened = true;
	});

	type Row = {
		id: string;
		namespace: string;
		labels: Labels;
		attachments: Attachments;
		/** By its own protection; its namespace's or warehouse's is not told here. */
		protected: boolean;
		project: string | null;
		/** The figures are `undefined` until read, which sorts the row last. */
		rows: number | undefined;
		bytes: number | undefined;
		modified: number | undefined;
	};

	/** A commit's time in milliseconds; undefined without an offset, because `Date.parse` would read it as local time. */
	const instant = (at: string | null): number | undefined => {
		if (at === null || !/(Z|[+-]\d\d:?\d\d)$/.test(at)) return undefined;
		const ms = Date.parse(at);
		return Number.isNaN(ms) ? undefined : ms;
	};

	/** Whether the list is narrowed by namespace here. */
	const byNamespace = $derived(extra.includes('namespace') && !found);
	const wantedLabels = $derived(view.picks('label'));
	const wantedNamespaces = $derived(byNamespace ? view.picks('namespace') : []);
	/** Until the labels are read, which tables carry one is not known, and neither is how many. */
	const reading = $derived(
		tables === null || (!found && wantedLabels.length > 0 && labels.state.kind === 'loading'),
	);
	const all = $derived(
		(tables ?? []).map(({ name: id, protected: isProtected }) => ({
			id,
			namespace: parentNamespace(id),
			protected: isProtected,
			...labels.of('table', id),
			project: projectOf(id),
		})),
	);
	const kept = $derived(
		all.filter(
			(r) =>
				(found || wantedLabels.length === 0 || wantedLabels.some((name) => name in r.labels)) &&
				(wantedNamespaces.length === 0 || wantedNamespaces.includes(r.namespace)),
		),
	);
	const rows = $derived(
		kept.map((r): Row => {
			const known = figures.get(r.id)?.current;
			return {
				...r,
				rows: known?.rows ?? undefined,
				bytes: known?.bytes ?? undefined,
				modified: instant(known?.modified ?? null),
			};
		}),
	);

	/** Those of the tables listed, and those picked, which may hold no table any more. */
	const namespaces = $derived(
		[...new Set([...all.map((r) => r.namespace), ...wantedNamespaces])].sort(),
	);
	/** Whether they are all in one warehouse, which their names then need not say. */
	const oneWarehouse = $derived(!more && new Set(namespaces.map(warehouseOf)).size === 1);
	const namespaceLabel = (ns: string): string =>
		oneWarehouse && pathInWarehouse(ns) !== '' ? pathInWarehouse(ns) : catalogPath(ns);

	const filters = $derived([
		labelFilter(labels.names),
		...(byNamespace && (namespaces.length > 1 || wantedNamespaces.length > 0)
			? [
					{
						name: 'namespace',
						label: 'Namespace',
						options: namespaces.map((ns) => ({ value: ns, label: namespaceLabel(ns) })),
					},
				]
			: []),
	]);

	const FIGURE_COLUMNS = new Set(['rows', 'size', 'modified']);
	const FIGURE_HEAD = 'px-2 w-28 text-right';
	const FIGURE_CELL = 'px-2 text-right tabular-nums';
	const byFigure = {
		sortUndefined: 'last',
		sortDescFirst: false,
		enableGlobalFilter: false,
	} as const;

	const COLUMNS: ColumnDef<Row>[] = [
		{
			id: 'table',
			accessorKey: 'id',
			header: sortableHeader('Table'),
			cell: ({ row }) => renderSnippet(tableCell, row.original),
		},
		{
			id: 'project',
			accessorFn: (r) => r.project ?? '',
			header: sortableHeader('Project'),
			cell: ({ row }) => renderSnippet(projectCell, row.original),
			meta: { headerClass: 'w-32' },
		},
		{
			id: 'namespace',
			accessorKey: 'namespace',
			header: sortableHeader('Namespace'),
			cell: ({ row }) => renderSnippet(nsCell, row.original),
			meta: { headerClass: 'w-48' },
		},
		{
			id: 'rows',
			accessorKey: 'rows',
			...byFigure,
			header: sortableHeader('Rows'),
			cell: ({ row }) => renderSnippet(figureCell, { row: row.original, of: 'rows' as const }),
			meta: { headerClass: FIGURE_HEAD, cellClass: FIGURE_CELL },
		},
		{
			id: 'size',
			accessorKey: 'bytes',
			...byFigure,
			header: sortableHeader('Size'),
			cell: ({ row }) => renderSnippet(figureCell, { row: row.original, of: 'bytes' as const }),
			meta: { headerClass: FIGURE_HEAD, cellClass: FIGURE_CELL },
		},
		{
			id: 'modified',
			accessorKey: 'modified',
			...byFigure,
			header: sortableHeader('Last change'),
			cell: ({ row }) => renderSnippet(figureCell, { row: row.original, of: 'modified' as const }),
			meta: { headerClass: 'w-40 px-2 text-right', cellClass: FIGURE_CELL },
		},
		{
			id: 'labels',
			accessorFn: (r) => labelChips(r.labels).join(' '),
			header: sortableHeader('Labels'),
			cell: ({ row }) => renderSnippet(labelsCell, row.original),
			meta: { headerClass: 'w-40' },
		},
	];
	const columns = $derived(
		COLUMNS.filter(
			({ id }) => (id !== 'project' && id !== 'namespace') || extra.some((name) => name === id),
		),
	);

	const table = listTable({
		view: untrack(() => view),
		rows: () => rows,
		columns: () => columns,
		searched: () => !found,
	});

	const sortedByFigure = $derived(view.sorting.some((s) => FIGURE_COLUMNS.has(s.id)));
	/** How many tables a sort by a figure reads, in name order. */
	const FIGURE_SORT_LIMIT = 200;
	const left = $derived(table.getFilteredRowModel().rows.length);
	/** The tables whose figures are needed. */
	const wanted = $derived(
		sortedByFigure
			? table
					.getFilteredRowModel()
					.rows.slice(0, FIGURE_SORT_LIMIT)
					.map((r) => r.original.id)
			: table.getRowModel().rows.map((r) => r.original.id),
	);
	$effect(() => askFigures(wanted));
	/** A table outside this is never read, and its cells say so. */
	const read = $derived(new Set(wanted));
	const unread = $derived(
		sortedByFigure ? wanted.filter((id) => figures.get(id)?.current === undefined).length : 0,
	);

	function open(row: Row): void {
		// eslint-disable-next-line svelte/no-navigation-without-resolve -- an href #lib/scope.ts resolved
		void goto(hrefOf(row.project, row.id));
	}

	const emptyMessage = $derived.by((): string => {
		const labelled = wantedLabels.length > 0 ? ` and carries ${labelsInWords(wantedLabels)}` : '';
		const within = wantedNamespaces.length > 0 ? ' in the namespaces picked' : '';
		if (view.q)
			return `No table you can see${within} has “${view.q}” in its name${found ? '' : ' or labels'}${labelled}.`;
		if (wantedLabels.length > 0)
			return `No table you can see${within} carries ${labelsInWords(wantedLabels)}.`;
		return within ? `No table you can see lies${within}.` : none;
	});
</script>

{#snippet tableCell(row: Row)}
	<Link class="text-foreground underline underline-offset-2" href={hrefOf(row.project, row.id)}
		>{leafSegment(row.id)}</Link
	>
	{#if row.protected}<Badge variant="secondary" class="ml-1.5 align-middle">Protected</Badge>{/if}
{/snippet}
{#snippet projectCell(row: Row)}
	{#if row.project}{row.project}{:else}<span class="text-muted-foreground">—</span>{/if}
{/snippet}
{#snippet labelsCell(row: Row)}
	<LabelChips labels={row.labels} attachments={row.attachments} />
{/snippet}
{#snippet nsCell(row: Row)}
	<Link
		class="text-muted-foreground hover:text-foreground no-underline hover:underline"
		href={namespaceHref(row.project, row.namespace)}>{namespaceLabel(row.namespace)}</Link
	>
{/snippet}
{#snippet figureCell({ row, of }: { row: Row; of: 'rows' | 'bytes' | 'modified' })}
	{@const known = figures.get(row.id)?.current}
	{#if known === undefined && !read.has(row.id)}
		<span class="text-muted-foreground">Not read</span>
	{:else if known === undefined}
		<Skeleton class="ml-auto h-3.5 w-14" aria-hidden="true" /><span class="sr-only">Reading</span>
	{:else if known[of] === undefined}
		<span class="text-muted-foreground">Unavailable</span>
	{:else if of === 'rows' && typeof known.rows === 'number'}
		{figure(known.rows)}
	{:else if of === 'bytes' && typeof known.bytes === 'number'}
		{formatBytes(known.bytes)}
	{:else if of === 'modified' && typeof known.modified === 'string'}
		{#if row.modified === undefined}{known.modified}{:else}<Moment at={known.modified} />{/if}
	{:else}
		—
	{/if}
{/snippet}

{#snippet filterMenu()}
	<FilterMenu {view} {filters} />
{/snippet}

<ListBar
	{view}
	noun="table"
	kept={left}
	total={reading || more ? null : all.length}
	filters={filterMenu}
	{beside}
/>
{#if labels.state.kind === 'ready'}
	<LabelIndexNotice failures={labels.state.failures} filtering={wantedLabels.length > 0} />
{/if}
{#if sortedByFigure && left > FIGURE_SORT_LIMIT}
	<p class="text-muted-foreground mb-2 text-sm" data-testid="figure-sort-bound">
		The sort reads the figures of the first {FIGURE_SORT_LIMIT} of these {left} tables, in name order.
		A table whose figures are not read comes last. Narrow the list to sort it whole.
	</p>
{/if}
{#if unread > 0}
	<!-- The count is hidden from screen readers, which would announce it at every answer. -->
	<div class="mb-2 flex items-center gap-2" data-testid="figure-sort-reading">
		<Spinner label="Reading the tables’ figures…" />
		<span class="text-muted-foreground text-sm" aria-hidden="true"
			>Reading the figures of {unread} more table{unread === 1 ? '' : 's'} to sort them</span
		>
	</div>
{/if}
{#if more}
	<p class="text-muted-foreground mb-2 text-sm" data-testid="tables-more">
		The list stops at {all.length} tables, in name order. There may be more: search by name or pick a
		label to find another.
	</p>
{/if}
<div {@attach fadeEdges} {@attach plainClicksOnly}>
	<DataTable
		{table}
		loading={reading}
		{refreshing}
		{emptyMessage}
		onrowclick={open}
		rowLabel={(row) => `Open table ${catalogPath(row.id)}`}
	/>
</div>
