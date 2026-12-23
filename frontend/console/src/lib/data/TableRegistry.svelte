<script lang="ts">
	import Link from '#lib/Link.svelte';
	// A project's tables, or with `project={null}` the first tables the reader may see, which a search or a label narrows.
	//
	// No listing holds a table's rows, size and last change, so they are read per table, for the page shown. A sort by
	// one of them reads up to `FIGURE_SORT_LIMIT` tables, and a table whose figures are not read sorts last.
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
	} from '@ui-kit/core/data-table';
	import { Plus } from '@lucide/svelte';
	import { resolve } from '$app/paths';
	import { page } from '$app/state';
	import { untrack } from 'svelte';
	import { SvelteMap } from 'svelte/reactivity';
	import * as Alert from '@ui-kit/core/alert';
	import { Badge } from '@ui-kit/core/badge';
	import { Button } from '@ui-kit/core/button';
	import { Skeleton } from '@ui-kit/core/skeleton';
	import { Spinner } from '@ui-kit/core/spinner';
	import { formatBytes, formatZoned } from '@ui-kit/core/utils';
	import type { ApiResult } from '#lib/api/client.ts';
	import type { ProjectSummary } from '#lib/catalog.ts';
	import { fetchTables, type FoundTable, type FoundTables } from './remote/catalog.api';
	import TableDeclareForm from './TableDeclareForm.svelte';
	import { projectOf } from './project-of.ts';
	import { joinTables, listNamespaces } from './warehouse-lists.ts';
	import { SettledText } from '#lib/settled-text.svelte.ts';
	import { namespaceHref, tableHref } from '#lib/scope.ts';
	import { ProjectIndexRead } from './project-index.svelte.ts';
	import RowDrawer from './RowDrawer.svelte';
	import {
		leafSegment,
		namespacesAbove,
		parentNamespace,
		warehouseOf,
	} from '#lib/api/identifiers.ts';
	import WriteGateNote from '#lib/people/WriteGateNote.svelte';
	import { gateOf, judge } from '#lib/remote/my-permissions.svelte.ts';
	import { LabelIndexRead } from './label-index.svelte.ts';
	import LabelChips from './LabelChips.svelte';
	import LabelFilter from './LabelFilter.svelte';
	import LabelIndexNotice from './LabelIndexNotice.svelte';
	import { labelChips, type Attachments, type Labels } from './labels.ts';
	import { catalogPath, pathInWarehouse } from '#lib/catalog-trail.ts';
	import { CopyButton } from '@ui-kit/core/copy-button';
	import { commitTick, liveRead } from '#lib/live/tick.svelte.ts';
	import { readTableFigures, type TableFigures } from './table-figures.ts';

	const PAGE_SIZE = 25;

	let {
		project: scope,
		warehouses = [],
		label: labelFilter,
		onlabelchange,
		frame = 'page',
	}: {
		project: string | null;
		/** The project's. */
		warehouses?: ProjectSummary['warehouses'];
		/** The label the rows are filtered to; `''` for any. */
		label: string;
		onlabelchange: (label: string) => void;
		/** `panel` for the workbench. */
		frame?: 'page' | 'panel';
	} = $props();

	/** How many tables are listed where they are not a project's. */
	const FIRST = 100;

	const search = new SettledText();
	/** The text a project's rows are filtered to; without a project the catalog searches. */
	let globalFilter = $state('');

	const warehouseIds = $derived(warehouses.map((w) => w.id));
	const lists = $derived(
		scope === null
			? [{ q: search.settled || undefined, label: labelFilter || undefined, enough: FIRST }]
			: warehouseIds.map((warehouse) => ({ warehouse })),
	);
	const listsKey = $derived(JSON.stringify(lists));

	const byName = (found: FoundTables): FoundTable[] =>
		found.tables.toSorted((a, b) => (a.name < b.name ? -1 : 1));

	// The workbench mounts this again each time its tab is shown, so it starts with the last rows read.
	const lastRead = untrack(() => joinTables(lists.map((list) => fetchTables(list).current)));
	let tables = $state.raw<FoundTable[] | null>(lastRead?.ok ? byName(lastRead.data) : null);
	let more = $state(lastRead?.ok === true && lastRead.data.more);
	let lastStatus = $state(lastRead?.ok ? 200 : 0);
	let settled = $state(lastRead !== undefined); // `lastStatus` is 0 both before the first answer and after a network error
	/** The `listsKey` that `tables` answers. */
	let answeredKey = $state(untrack(() => listsKey));

	const projects = new ProjectIndexRead();

	const unauthorized = $derived(tables === null && lastStatus === 401);
	const offline = $derived(tables === null && settled && lastStatus !== 401);

	/** Whether the rows on screen still answer an earlier search or label. */
	const answering = $derived(listsKey !== answeredKey);
	const emptyMessage = $derived.by(() => {
		if (search.settled)
			return `No table you can see has “${search.settled}” in its name${labelFilter ? ` and carries the label ${labelFilter}` : ''}.`;
		return labelFilter
			? `No table you can see carries the label ${labelFilter}.`
			: `No tables visible to you. The list holds only the tables you have access to: ask a project admin for access${declarable.length > 0 ? ', or declare one' : ''}.`;
	});

	// A table is added to a namespace, so the namespaces are asked: those directly under the project's warehouses, and
	// those that hold a table listed here. A deactivated warehouse takes no table.
	const CREATE = 'can_create_table';
	/** Null until the warehouses are read. */
	let listed = $state.raw<readonly string[] | null>(null);
	const deactivated = $derived(
		scope === null
			? projects.index?.deactivated
			: new Set(warehouses.filter((w) => w.status === 'deactivated').map((w) => w.id)),
	);
	/** Empty until every read has answered, so that they are one question. */
	const namespaces = $derived.by(() => {
		if (tables === null || listed === null || deactivated === undefined) return [];
		const found = new Set([...listed, ...tables.flatMap((t) => namespacesAbove(t.name))]);
		return [...found].filter((ns) => !deactivated.has(warehouseOf(ns))).sort();
	});
	$effect(() => {
		judge(namespaces.map((id) => ({ kind: 'namespace' as const, id, relations: [CREATE] })));
	});
	const createGates = $derived(namespaces.map((id) => gateOf({ kind: 'namespace', id }, CREATE)));
	const declarable = $derived(namespaces.filter((_, i) => createGates[i]?.state === 'allowed'));

	let declaring = $state(false);

	const labels = new LabelIndexRead();

	const figures = new SvelteMap<string, ApiResult<TableFigures> | 'reading'>();
	/** The tables whose figures were asked for since the list was last read. */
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

	async function loadTables(): Promise<void> {
		const key = listsKey;
		const res = joinTables(await Promise.all(lists.map((list) => fetchTables(list))));
		// Another search or label was picked meanwhile, and its own reading is under way.
		if (res === undefined || key !== listsKey) return;
		settled = true;
		if (res.ok) {
			tables = byName(res.data);
			more = res.data.more;
			lastStatus = 200;
			// A commit may have changed any table, so the figures on screen are read again.
			if (key === answeredKey) asked = new Set();
		} else {
			// The rows of another search would read as this one's.
			if (key !== answeredKey) tables = null;
			lastStatus = res.status;
		}
		answeredKey = key;
	}

	async function loadNamespaces(): Promise<void> {
		const asked = warehouseIds;
		const answer = await listNamespaces(asked);
		if (asked.join() === warehouseIds.join()) listed = answer.namespaces;
	}

	async function loadLabels(): Promise<void> {
		await (scope === null ? projects.load() : projects.visible.load());
		void labels.load(projects.visible.state);
	}

	// The commit feed, because only an estate admin may read the control feed.
	liveRead(
		commitTick,
		() => loadTables(),
		() => listsKey,
	);
	liveRead(commitTick, () => loadLabels());
	liveRead(
		commitTick,
		() => loadNamespaces(),
		() => warehouseIds.join(),
	);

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

	const baseRows = $derived(
		(tables ?? []).map(({ name: id, protected: isProtected }) => ({
			id,
			namespace: parentNamespace(id),
			protected: isProtected,
			...labels.of('table', id),
			project: scope ?? (projects.index ? projectOf(projects.index, id) : null),
		})),
	);
	const keptRows = $derived(
		scope === null ? baseRows : baseRows.filter((r) => !labelFilter || labelFilter in r.labels),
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

	/** The warehouse of every table listed; `null` when they differ or more tables may follow. */
	const sharedWarehouse = $derived.by(() => {
		const all = new Set(keptRows.map((r) => warehouseOf(r.id)));
		return all.size === 1 && !more ? ([...all][0] ?? null) : null;
	});
	const namespaceLabel = (ns: string): string =>
		sharedWarehouse !== null && pathInWarehouse(ns) !== '' ? pathInWarehouse(ns) : catalogPath(ns);

	let sorting = $state<SortingState>([]);
	let pagination = $state<PaginationState>({ pageIndex: 0, pageSize: PAGE_SIZE });
	function toFirstPage(): void {
		pagination = { ...pagination, pageIndex: 0 };
	}

	let drawerOpen = $state(false);
	let drawerRow = $state<Row | null>(null);
	function openDrawer(row: Row): void {
		drawerRow = row;
		drawerOpen = true;
	}

	const FIGURE_COLUMNS = new Set(['rows', 'size', 'modified']);
	const FIGURE_HEAD = 'px-2 w-32 text-right';
	const FIGURE_CELL = 'px-2 text-right tabular-nums';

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
			meta: { headerClass: 'w-56 px-2 text-right', cellClass: FIGURE_CELL },
		},
		{
			id: 'labels',
			accessorFn: (r) => labelChips(r.labels).join(' '),
			header: sortableHeader('labels'),
			cell: ({ row }) => renderSnippet(labelsCell, row.original),
			meta: { headerClass: 'w-40' },
		},
	];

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
				return scope === null ? '' : globalFilter;
			},
			// Never past the last page, since the rows can shrink under it. `getPrePaginationRowModel` does not read
			// the pagination, so this is no cycle.
			get pagination() {
				const last = Math.max(
					0,
					Math.ceil(table.getPrePaginationRowModel().rows.length / pagination.pageSize) - 1,
				);
				return pagination.pageIndex > last ? { ...pagination, pageIndex: last } : pagination;
			},
		},
		// Each figure that is read changes `data`, which would otherwise send the reader back to the first page.
		autoResetPageIndex: false,
		onSortingChange: (u) => {
			sorting = typeof u === 'function' ? u(sorting) : u;
			toFirstPage();
		},
		onGlobalFilterChange: (u) => {
			globalFilter = typeof u === 'function' ? u(globalFilter) : u;
			toFirstPage();
		},
		// From the table's state, which is never past the last page.
		onPaginationChange: (u) =>
			(pagination = typeof u === 'function' ? u(table.getState().pagination) : u),
		getCoreRowModel: getCoreRowModel(),
		getSortedRowModel: getSortedRowModel(),
		getFilteredRowModel: getFilteredRowModel(),
		getPaginationRowModel: getPaginationRowModel(),
	});

	const sortedByFigure = $derived(sorting.some((s) => FIGURE_COLUMNS.has(s.id)));
	/** How many tables a sort by a figure reads, in name order. The rest sort last, and the list says so. */
	const FIGURE_SORT_LIMIT = 200;
	const kept = $derived(table.getFilteredRowModel().rows.length);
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
		sortedByFigure ? wanted.filter((id) => figures.get(id) === 'reading').length : 0,
	);
</script>

{#snippet tableCell(row: Row)}
	<Link
		class="text-foreground font-mono no-underline hover:underline"
		href={tableHref(row.project, row.id)}>{leafSegment(row.id)}</Link
	>
	{#if row.protected}<Badge variant="secondary" class="ml-1.5 align-middle">Protected</Badge>{/if}
{/snippet}
{#snippet projectCell(row: Row)}
	{#if row.project}<span class="font-mono">{row.project}</span>{:else}<span
			class="text-muted-foreground font-mono">—</span
		>{/if}
{/snippet}
{#snippet labelsCell(row: Row)}
	<LabelChips labels={row.labels} attachments={row.attachments} />
{/snippet}
{#snippet nsCell(row: Row)}
	<Link
		class="text-muted-foreground hover:text-foreground font-mono no-underline"
		href={namespaceHref(row.project, row.namespace)}>{namespaceLabel(row.namespace)}</Link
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
		{#if frame === 'panel'}<h2 class="text-base">Tables</h2>{/if}
		<span class="text-muted-foreground text-sm"
			>{scope !== null
				? 'The tables you may see in this project.'
				: 'The tables you may see, each with its project.'}</span
		>
		{#if declarable.length > 0}
			<Button variant="outline" size="sm" class="ml-auto" onclick={() => (declaring = true)}>
				<Plus size={12} /> Declare table
			</Button>
		{/if}
	</header>

	<TableDeclareForm
		open={declaring && !unauthorized}
		namespaces={declarable}
		partial
		onclose={() => (declaring = false)}
		onchanged={loadTables}
	/>
	<WriteGateNote gates={createGates} />

	{#if unauthorized}
		<Alert.Root variant="warning" size="sm" class="text-sm">
			<Alert.Title>
				You are signed out. <a
					class="underline"
					href={resolve(`auth/login?redirect=${encodeURIComponent(page.url.pathname)}`)}>Sign in</a
				> to see the tables.
			</Alert.Title>
		</Alert.Root>
	{:else}
		<div class="mb-2.5 flex flex-wrap items-center gap-2">
			<DataTableTextFilter
				bind:value={
					() => (scope === null ? search.typed : globalFilter),
					(v) => {
						if (scope === null) search.type(v);
						else globalFilter = v;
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
		{#if offline}
			<Alert.Root variant="destructive" size="sm" class="text-sm">
				<Alert.Title
					>The catalog could not be reached{lastStatus === 0 ? '' : ` (HTTP ${lastStatus})`}. Trying
					again.</Alert.Title
				>
			</Alert.Root>
		{:else}
			{#if labels.state.kind === 'ready'}
				<LabelIndexNotice failures={labels.state.failures} filtering={labelFilter !== ''} />
			{/if}
			{#if sortedByFigure && kept > FIGURE_SORT_LIMIT}
				<p class="text-muted-foreground mb-2 text-sm" data-testid="figure-sort-bound">
					Sorted by the figures of the first {FIGURE_SORT_LIMIT} of {kept} tables, in name order; the
					others are not read for the sort and come last. Narrow the list to sort it whole.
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
			{#if more && !answering}
				<p class="text-muted-foreground mb-2 text-sm" data-testid="tables-more">
					The first {tables?.length} tables by name{search.settled || labelFilter
						? ' that match'
						: ''}. There may be more. Search by name or pick a label to find another.
				</p>
			{/if}
			<DataTable
				{table}
				loading={tables === null ||
					answering ||
					(scope !== null && labelFilter !== '' && labels.state.kind === 'loading')}
				{emptyMessage}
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
				<Link class="font-mono" href={namespaceHref(drawerRow.project, drawerRow.namespace)}
					>{catalogPath(drawerRow.namespace)}</Link
				>
			</dd>
			<dt class="text-muted-foreground">labels</dt>
			<dd class="m-0">
				<LabelChips labels={drawerRow.labels} attachments={drawerRow.attachments} />
			</dd>
		</dl>
		<div class="flex gap-2">
			<Button variant="outline" size="sm" href={tableHref(drawerRow.project, drawerRow.id)}
				>Open detail</Button
			>
			<Button
				variant="outline"
				size="sm"
				href={tableHref(drawerRow.project, drawerRow.id, 'tab=preview')}>Preview</Button
			>
			<Button
				variant="outline"
				size="sm"
				href={tableHref(drawerRow.project, drawerRow.id, 'tab=access')}>Access</Button
			>
		</div>
	{/if}
</RowDrawer>
