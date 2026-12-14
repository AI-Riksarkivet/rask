<script lang="ts">
	import Link from '#lib/Link.svelte';
	// A project's tables (the Tables tab of its Overview), or every table the reader is answered with
	// its project beside it (the workbench's Tables panel), on the design system's DataTable: each
	// table's name, namespace, rows, size and last change, sortable, 25 a page, with a text search and
	// a LABEL filter (the labels each table carries, ADR 0211). The warehouse every row shares is said
	// once above the list rather than in each row.
	//
	// Rows, size and last change are no listing's: each is read per table (`readTableFigures`: the
	// spec's stats and the newest entry of the commit log), for the rows on the page shown, through one
	// queue of at most four tables at once. Sorting by one of them reads the figures of every row the
	// filters keep, through the same queue, and rows whose figures are not read yet sort last.
	import {
		createSvelteTable,
		DataTable,
		DataTableTextFilter,
		getCoreRowModel,
		getFilteredRowModel,
		getPaginationRowModel,
		getSortedRowModel,
		renderSnippet,
		sortableHeader,
		type ColumnDef,
		type PaginationState,
		type SortingState,
	} from '@riksarkivet/ui/data-table';
	import { Plus } from '@lucide/svelte';
	import { resolve } from '$app/paths';
	import { page } from '$app/state';
	import { untrack } from 'svelte';
	import { SvelteMap } from 'svelte/reactivity';
	import * as Alert from '@riksarkivet/ui/alert';
	import { Button } from '@riksarkivet/ui/button';
	import { Skeleton } from '@riksarkivet/ui/skeleton';
	import { Spinner } from '@riksarkivet/ui/spinner';
	import { formatBytes, formatZoned } from '@riksarkivet/ui/utils';
	import type { ApiResult } from '#lib/api/client.ts';
	import { fetchTables } from './remote/catalog.api';
	import TableDeclareForm from './TableDeclareForm.svelte';
	import { projectOf } from './project-of.ts';
	import { namespaceHref, tableHref } from '#lib/scope.ts';
	import { ProjectIndexRead } from './project-index.svelte.ts';
	import RowDrawer from './RowDrawer.svelte';
	import { leafSegment, parentNamespace, warehouseOf } from '#lib/api/identifiers.ts';
	import { LabelIndexRead } from './label-index.svelte.ts';
	import LabelChips from './LabelChips.svelte';
	import LabelFilter from './LabelFilter.svelte';
	import LabelIndexNotice from './LabelIndexNotice.svelte';
	import { labelChips, type Labels } from './labels.ts';
	import { catalogPath, pathInWarehouse } from '#lib/catalog-trail.ts';
	import { CopyButton } from '@riksarkivet/ui/copy-button';
	import { commitTick, liveRead } from '#lib/live/tick.svelte.ts';
	import { readTableFigures, type TableFigures } from './table-figures.ts';

	/** How many tables a page lists. */
	const PAGE_SIZE = 25;

	// Seeded from the shared read instance: a registry mounted again (the workbench remounts a panel
	// whenever its tab is shown) paints the last rows read at once, and `load` refreshes them.
	const lastRead = fetchTables().current;
	let tables = $state<string[] | null>(lastRead?.ok ? [...lastRead.data.tables].sort() : null);
	let lastStatus = $state(lastRead?.ok ? 200 : 0);
	let settled = $state(lastRead !== undefined); // distinguishes "still loading" (0, unsettled) from a network error (0, settled)

	/** The project whose tables the registry lists, or `null` for every table the reader is answered,
	 *  each with its project. Narrowing to a project is a view over the rows the catalog already
	 *  answered within the reader's grants, never a boundary. */
	let {
		project: scope,
		label: labelFilter,
		onlabelchange,
		frame = 'page',
	}: {
		project: string | null;
		/** The label the rows are filtered to (`''`: any label), held by whoever mounts the registry. */
		label: string;
		onlabelchange: (label: string) => void;
		/** Where the registry is drawn: a section of its project's page, or a workbench panel (the
		 *  panel's whole width, with a slim inset). */
		frame?: 'page' | 'panel';
	} = $props();

	// Each row's project, its warehouse's (the first segment of its id).
	const projects = new ProjectIndexRead();

	const unauthorized = $derived(tables === null && lastStatus === 401);
	const offline = $derived(tables === null && settled && lastStatus !== 401);

	let declaring = $state(false);

	/** The labels each listed table carries, read per project the caller can see (ADR 0211). */
	const labels = new LabelIndexRead();

	/** Each table's figures once read: its answer, or `'reading'` while the read is out. */
	const figures = new SvelteMap<string, ApiResult<TableFigures> | 'reading'>();
	/** The tables whose figures were asked since the list was last read. Plain: asking renders nothing. */
	let asked = new Set<string>();

	function askFigures(ids: readonly string[]): void {
		untrack(() => {
			for (const id of ids) {
				if (asked.has(id)) continue;
				asked.add(id);
				if (!figures.has(id)) figures.set(id, 'reading');
				void readTableFigures(id).then((answer) => figures.set(id, answer));
			}
		});
	}

	async function load(): Promise<void> {
		const [res] = await Promise.all([fetchTables(), projects.load()]);
		settled = true;
		void labels.load(projects.visible.state);
		if (res.ok) {
			// A copy + sort, not toSorted() — the latter is ES2023, above the repo's Safari-16 floor.
			tables = [...res.data.tables].sort();
			lastStatus = 200;
			// A commit may have changed any table's figures: those on screen are read again, each once,
			// and the last answer stays painted until the new one lands.
			asked = new Set();
		} else {
			lastStatus = res.status; // status 0 (offline/timeout) now reads as offline, not a stuck spinner
		}
	}

	// The COMMIT cursor, not the catalog control feed: the control feed is estate-admin only (a terminal
	// 403 for everyone else), while this registry is for any signed-in user — and a table appearing is a
	// commit the catalog announces (it records its creator on one), so the feed, judged per caller, sees it.
	// A transient failure keeps the last-good rows and re-reads on the next advance, so "retrying" is
	// still honest.
	liveRead(commitTick, () => load());

	type Row = {
		id: string;
		namespace: string;
		labels: Labels;
		project: string | null;
		/** Each `undefined` while not read, so a sort by it puts the row last. */
		rows: number | undefined;
		bytes: number | undefined;
		modified: number | undefined;
	};

	/** A commit time as a sortable instant; one with no offset is not read as local time. */
	const instant = (at: string | null): number | undefined => {
		if (at === null || !/(Z|[+-]\d\d:?\d\d)$/.test(at)) return undefined;
		const ms = Date.parse(at);
		return Number.isNaN(ms) ? undefined : ms;
	};

	const baseRows = $derived(
		(tables ?? []).map((id) => ({
			id,
			namespace: parentNamespace(id),
			labels: labels.of('table', id),
			project: projects.index ? projectOf(projects.index, id) : null,
		})),
	);
	// A project's rows are known once each row's project is: while the index loads the list is
	// loading, and when it failed the list says why rather than showing every row, or none.
	const indexWaits = $derived(scope !== null && projects.state.kind === 'loading');
	const indexFailure = $derived(
		scope !== null && projects.state.kind === 'failed' ? projects.state.reason : null,
	);
	const keptRows = $derived(
		baseRows.filter(
			(r) => (!labelFilter || labelFilter in r.labels) && (scope === null || r.project === scope),
		),
	);
	const rows = $derived(
		keptRows.map((r): Row => {
			const answer = figures.get(r.id);
			const known = answer !== undefined && answer !== 'reading' && answer.ok ? answer.data : null;
			return {
				...r,
				rows: known?.rows ?? undefined,
				bytes: known?.bytes ?? undefined,
				modified: instant(known?.modified ?? null),
			};
		}),
	);
	/** Where a row's page is: under the project listed, or under the row's own project. */
	const rowScope = (row: Row): string | null => scope ?? row.project;

	/** The warehouse every listed table lies in, said once above the list; `null` when they differ. */
	const sharedWarehouse = $derived.by(() => {
		const all = new Set(keptRows.map((r) => warehouseOf(r.id)));
		return all.size === 1 ? ([...all][0] ?? null) : null;
	});
	/** A namespace as its row shows it: inside the shared warehouse, or whole. */
	const namespaceLabel = (ns: string): string =>
		sharedWarehouse !== null && pathInWarehouse(ns) !== '' ? pathInWarehouse(ns) : catalogPath(ns);

	let sorting = $state<SortingState>([]);
	let globalFilter = $state('');
	let pagination = $state<PaginationState>({ pageIndex: 0, pageSize: PAGE_SIZE });
	function toFirstPage(): void {
		pagination = { ...pagination, pageIndex: 0 };
	}

	// Goal cond 8: a row click opens the table's drawer; a click on a link in the row is the link's
	// (the data table leaves a click on a control to the control).
	let drawerOpen = $state(false);
	let drawerRow = $state<Row | null>(null);
	function openDrawer(row: Row): void {
		drawerRow = row;
		drawerOpen = true;
	}

	/** The figure columns: their values are read per table, so a sort by one reads every kept row's. */
	const FIGURE_COLUMNS = new Set(['rows', 'size', 'modified']);
	const FIGURE_HEAD = 'w-32 text-right';
	const FIGURE_CELL = 'text-right tabular-nums';

	const allColumns: ColumnDef<Row>[] = [
		{
			id: 'table',
			accessorKey: 'id',
			header: sortableHeader('table'),
			cell: ({ row }) => renderSnippet(tableCell, row.original),
		},
		{
			id: 'project',
			accessorFn: (r) => r.project ?? '',
			header: sortableHeader('project'),
			cell: ({ row }) => renderSnippet(projectCell, row.original),
			meta: { headerClass: 'w-32' },
		},
		{
			id: 'namespace',
			accessorKey: 'namespace',
			header: sortableHeader('namespace'),
			cell: ({ row }) => renderSnippet(nsCell, row.original),
			meta: { headerClass: 'w-48' },
		},
		{
			id: 'rows',
			accessorKey: 'rows',
			sortUndefined: 'last',
			sortDescFirst: false,
			header: sortableHeader('rows'),
			cell: ({ row }) => renderSnippet(figureCell, { row: row.original, figure: 'rows' as const }),
			meta: { headerClass: FIGURE_HEAD, cellClass: FIGURE_CELL },
		},
		{
			id: 'size',
			accessorKey: 'bytes',
			sortUndefined: 'last',
			sortDescFirst: false,
			header: sortableHeader('size'),
			cell: ({ row }) => renderSnippet(figureCell, { row: row.original, figure: 'bytes' as const }),
			meta: { headerClass: FIGURE_HEAD, cellClass: FIGURE_CELL },
		},
		{
			id: 'modified',
			accessorKey: 'modified',
			sortUndefined: 'last',
			sortDescFirst: false,
			header: sortableHeader('last modified'),
			cell: ({ row }) =>
				renderSnippet(figureCell, { row: row.original, figure: 'modified' as const }),
			meta: { headerClass: 'w-56 text-right', cellClass: FIGURE_CELL },
		},
		{
			id: 'labels',
			accessorFn: (r) => labelChips(r.labels).join(' '),
			header: sortableHeader('labels'),
			cell: ({ row }) => renderSnippet(labelsCell, row.original),
			meta: { headerClass: 'w-40' },
		},
	];

	// A project's own list names no project in each row.
	const columns = $derived(
		scope === null ? allColumns : allColumns.filter((c) => c.id !== 'project'),
	);
	const table = createSvelteTable({
		get data() {
			return rows;
		},
		get columns() {
			return columns;
		},
		state: {
			get sorting() {
				return sorting;
			},
			get globalFilter() {
				return globalFilter;
			},
			// Never past the last page, whatever moved the rows under it (a search, a re-list, the label filter
			// from the URL, the page size): the rows before paging read no pagination, so this reads no cycle.
			get pagination() {
				const last = Math.max(
					0,
					Math.ceil(table.getPrePaginationRowModel().rows.length / pagination.pageSize) - 1,
				);
				return pagination.pageIndex > last ? { ...pagination, pageIndex: last } : pagination;
			},
		},
		// The page is the reader's: a figure that lands re-sorts the rows (`data` changes) and keeps it. Only the
		// reader's own sort, search or label filter goes back to the first page.
		autoResetPageIndex: false,
		onSortingChange: (u) => {
			sorting = typeof u === 'function' ? u(sorting) : u;
			toFirstPage();
		},
		onGlobalFilterChange: (u) => {
			globalFilter = typeof u === 'function' ? u(globalFilter) : u;
			toFirstPage();
		},
		// An updater steps from the page shown, the clamped one, not from an index past the end.
		onPaginationChange: (u) =>
			(pagination = typeof u === 'function' ? u(table.getState().pagination) : u),
		getCoreRowModel: getCoreRowModel(),
		getSortedRowModel: getSortedRowModel(),
		getFilteredRowModel: getFilteredRowModel(),
		getPaginationRowModel: getPaginationRowModel(),
	});

	const sortedByFigure = $derived(sorting.some((s) => FIGURE_COLUMNS.has(s.id)));
	/** How many tables a sort by rows, size or last modified reads the figures of: the first this many the filters
	 *  keep, in name order. Past it the sort covers only those, and the list says so; the rest sort last. */
	const FIGURE_SORT_LIMIT = 200;
	const kept = $derived(table.getFilteredRowModel().rows.length);
	/** The tables whose figures the list needs: the page shown, or, under a figure sort, the first
	 *  `FIGURE_SORT_LIMIT` kept rows. */
	const wanted = $derived(
		sortedByFigure
			? table
					.getFilteredRowModel()
					.rows.slice(0, FIGURE_SORT_LIMIT)
					.map((r) => r.original.id)
			: table.getRowModel().rows.map((r) => r.original.id),
	);
	$effect(() => askFigures(wanted));
	/** Under a figure sort, the tables past the bound are never read: their cells say so, not "reading". */
	const read = $derived(new Set(wanted));
	const unread = $derived(
		sortedByFigure ? wanted.filter((id) => figures.get(id) === 'reading').length : 0,
	);
</script>

{#snippet tableCell(row: Row)}
	<!-- The table's own name: the namespace column beside it prints the path, so each cell says its
	     thing once. Search and sort read the full id (`accessorKey: 'id'`). -->
	<Link
		class="text-foreground font-mono no-underline hover:underline"
		href={tableHref(rowScope(row), row.id)}>{leafSegment(row.id)}</Link
	>
{/snippet}
{#snippet projectCell(row: Row)}
	{#if row.project}<span class="font-mono">{row.project}</span>{:else}<span
			class="text-muted-foreground font-mono">—</span
		>{/if}
{/snippet}
{#snippet labelsCell(row: Row)}
	<LabelChips labels={row.labels} />
{/snippet}
{#snippet nsCell(row: Row)}
	<Link
		class="text-muted-foreground hover:text-foreground font-mono no-underline"
		href={namespaceHref(rowScope(row), row.namespace)}>{namespaceLabel(row.namespace)}</Link
	>
{/snippet}
{#snippet figureCell({ row, figure }: { row: Row; figure: 'rows' | 'bytes' | 'modified' })}
	{@const answer = figures.get(row.id)}
	{#if answer === undefined && !read.has(row.id)}
		<span class="text-muted-foreground">not read</span>
	{:else if answer === undefined || answer === 'reading'}
		<Skeleton class="ml-auto h-3.5 w-14" aria-hidden="true" /><span class="sr-only">Reading</span>
	{:else if !answer.ok}
		<span class="text-muted-foreground">unavailable</span>
	{:else if figure === 'rows'}
		{answer.data.rows === null ? '—' : answer.data.rows.toLocaleString()}
	{:else if figure === 'bytes'}
		{formatBytes(answer.data.bytes)}
	{:else if answer.data.modifiedUnread}
		<span class="text-muted-foreground">unavailable</span>
	{:else if answer.data.modified === null}
		—
	{:else if row.modified === undefined}
		{answer.data.modified}
	{:else}
		{formatZoned(answer.data.modified)}
	{/if}
{/snippet}

<div class={['min-w-0', { 'p-3': frame === 'panel' }]}>
	<header class="mb-4 flex flex-wrap items-baseline gap-3">
		<h2 class={frame === 'panel' ? 'text-base' : 'text-xl'}>Tables</h2>
		<span class="text-muted-foreground text-sm"
			>{scope !== null
				? 'The tables you may see in this project.'
				: 'Every table you may see, with its project.'}</span
		>
		{#if !unauthorized}
			<Button variant="outline" size="sm" class="ml-auto" onclick={() => (declaring = true)}>
				<Plus size={12} /> Declare table
			</Button>
		{/if}
	</header>

	<TableDeclareForm
		open={declaring && !unauthorized}
		onclose={() => (declaring = false)}
		onchanged={load}
	/>

	{#if unauthorized}
		<Alert.Root variant="warning" size="sm" class="text-sm">
			<Alert.Title>
				You are signed out. <a
					class="underline"
					href={resolve(`auth/login?redirect=${encodeURIComponent(page.url.pathname)}`)}>Sign in</a
				> to see the tables.
			</Alert.Title>
		</Alert.Root>
	{:else if offline}
		<Alert.Root variant="destructive" size="sm" class="text-sm">
			<Alert.Title
				>The catalog could not be reached{lastStatus === 0 ? '' : ` (HTTP ${lastStatus})`}. Trying
				again.</Alert.Title
			>
		</Alert.Root>
	{:else}
		<div class="mb-2.5 flex flex-wrap items-center gap-2">
			<DataTableTextFilter
				bind:value={
					() => globalFilter,
					(v) => {
						globalFilter = v;
						toFirstPage();
					}
				}
				placeholder="Search tables…"
			/>
			<LabelFilter
				value={labelFilter}
				names={labels.names}
				onchange={(label) => {
					toFirstPage();
					onlabelchange(label);
				}}
			/>
			{#if sharedWarehouse !== null}
				<span class="text-muted-foreground ml-auto text-sm" data-testid="tables-warehouse"
					>In warehouse <span class="text-foreground font-mono">{sharedWarehouse}</span></span
				>
			{/if}
		</div>
		{#if labels.state.kind === 'ready'}
			<LabelIndexNotice failures={labels.state.failures} filtering={labelFilter !== ''} />
		{/if}
		{#if sortedByFigure && kept > FIGURE_SORT_LIMIT}
			<p class="text-muted-foreground mb-2 text-sm" data-testid="figure-sort-bound">
				Sorted by the figures of the first {FIGURE_SORT_LIMIT} of {kept} tables, in name order; the others
				are not read for the sort and come last. Narrow the list to sort it whole.
			</p>
		{/if}
		{#if unread > 0}
			<!-- The live region says one constant thing; the falling count beside it is for the eye only, so it is
			     not announced at every answer. -->
			<div class="mb-2 flex items-center gap-2" data-testid="figure-sort-reading">
				<Spinner label="Reading the tables’ figures…" />
				<span class="text-muted-foreground text-sm" aria-hidden="true"
					>Reading the figures of {unread} more table{unread === 1 ? '' : 's'} to sort them</span
				>
			</div>
		{/if}
		{#if indexFailure !== null}
			<Alert.Root
				variant="destructive"
				size="sm"
				class="text-sm"
				data-testid="project-index-failed"
			>
				<Alert.Title>The tables could not be placed in their projects: {indexFailure}.</Alert.Title>
			</Alert.Root>
		{:else}
			<DataTable
				{table}
				loading={tables === null ||
					indexWaits ||
					(labelFilter !== '' && labels.state.kind === 'loading')}
				emptyMessage={labelFilter
					? `No table you can see carries the label ${labelFilter}.`
					: 'No tables visible to you. The list holds only the tables you have access to: ask a project admin for access, or declare one.'}
				onrowclick={openDrawer}
			/>
		{/if}
	{/if}
</div>

<RowDrawer
	bind:open={drawerOpen}
	title={drawerRow ? catalogPath(drawerRow.id) : ''}
	description="This table’s entry in the catalog."
>
	{#if drawerRow}
		<dl class="m-0 grid grid-cols-[max-content_1fr] gap-x-3.5 gap-y-1.5 text-sm">
			<dt class="text-muted-foreground">table id</dt>
			<dd class="m-0 font-mono break-all">
				{drawerRow.id}<CopyButton value={drawerRow.id} label="table id" />
			</dd>
			<dt class="text-muted-foreground">namespace</dt>
			<dd class="m-0 break-all">
				<Link class="font-mono" href={namespaceHref(rowScope(drawerRow), drawerRow.namespace)}
					>{catalogPath(drawerRow.namespace)}</Link
				>
			</dd>
			<dt class="text-muted-foreground">labels</dt>
			<dd class="m-0"><LabelChips labels={drawerRow.labels} /></dd>
		</dl>
		<div class="flex gap-2">
			<Button variant="outline" size="sm" href={tableHref(rowScope(drawerRow), drawerRow.id)}
				>Open detail</Button
			>
			<!-- R18 table previewer: deep-link onto the detail pane's preview tab, which reads the
			     first N rows through the catalog's query door onto the shared data-table. -->
			<Button
				variant="outline"
				size="sm"
				href={tableHref(rowScope(drawerRow), drawerRow.id, 'tab=preview')}>Preview</Button
			>
			<Button
				variant="outline"
				size="sm"
				href={tableHref(rowScope(drawerRow), drawerRow.id, 'tab=access')}>Access</Button
			>
		</div>
	{/if}
</RowDrawer>
