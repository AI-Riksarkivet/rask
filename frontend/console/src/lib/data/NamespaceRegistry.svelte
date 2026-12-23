<script lang="ts">
	import Link from '#lib/Link.svelte';
	// A project's namespaces, with the controls to create and drop one. The rows come from two reads: each warehouse's
	// listing, which has the empty namespaces but only its first level, and its tables, which has the nested ones
	// that hold a table.
	import {
		createSvelteTable,
		DataTable,
		DataTableHeaderButton,
		DataTableTextFilter,
		getCoreRowModel,
		getFilteredRowModel,
		getPaginationRowModel,
		getSortedRowModel,
		renderComponent,
		renderSnippet,
		type ColumnDef,
		type PaginationState,
		type SortingState,
	} from '@ui-kit/core/data-table';
	import { Plus, Trash2 } from '@lucide/svelte';
	import * as Alert from '@ui-kit/core/alert';
	import { resolve } from '$app/paths';
	import { page } from '$app/state';
	import { fetchTables } from './remote/catalog.api';
	import NamespaceCreateForm, { type Banner } from './NamespaceCreateForm.svelte';
	import NamespaceDropDialog from './NamespaceDropDialog.svelte';
	import type { ProjectSummary } from '#lib/catalog.ts';
	import { joinNamespaces, joinTables, readNamespaces } from './warehouse-lists.ts';
	import ReadFailed from '#lib/ReadFailed.svelte';
	import { namespaceHref, warehouseHref } from '#lib/scope.ts';
	import { VisibleProjects } from './project-index.svelte.ts';
	import RowDrawer from './RowDrawer.svelte';
	import { LabelIndexRead } from './label-index.svelte.ts';
	import LabelChips from './LabelChips.svelte';
	import LabelFilter from './LabelFilter.svelte';
	import LabelIndexNotice from './LabelIndexNotice.svelte';
	import { labelChips, type Attachments, type Labels } from './labels.ts';
	import { commitTick, liveRead } from '#lib/live/tick.svelte.ts';
	import { namespacesAbove, warehouseOf } from '#lib/api/identifiers.ts';
	import { Button } from '@ui-kit/core/button';
	import { catalogPath, pathInWarehouse } from '#lib/catalog-trail.ts';
	import { CopyButton } from '@ui-kit/core/copy-button';
	import { gateOf, judge } from '#lib/remote/my-permissions.svelte.ts';
	import WriteGateNote from '#lib/people/WriteGateNote.svelte';

	let busy = $state(false);
	let banner = $state<Banner | null>(null);

	let {
		project,
		warehouses,
		label: labelFilter,
		onlabelchange,
	}: {
		project: string;
		/** The project's. */
		warehouses: ProjectSummary['warehouses'];
		/** The label the rows are filtered to; `''` for any. */
		label: string;
		onlabelchange: (label: string) => void;
	} = $props();

	const warehouseIds = $derived(warehouses.map((w) => w.id));
	/** A deactivated warehouse refuses every create and drop in it. */
	const active = $derived(warehouses.filter((w) => w.status === 'active').map((w) => w.id));

	// The rows are what the shared reads hold, never a copy of an answer, because a write made elsewhere changes them too:
	// an Undo is pressed in a message that outlives the page it came from.
	const tableReads = $derived(warehouseIds.map((warehouse) => fetchTables({ warehouse })));
	const answer = $derived(joinTables(tableReads.map((read) => read.current)));
	const namespaceReads = $derived(readNamespaces(warehouseIds));
	const listing = $derived(joinNamespaces(namespaceReads));
	const tables = $derived(answer?.ok ? answer.data.tables.map((t) => t.name) : null);
	const failure = $derived(answer?.ok === false ? answer : null);
	const unauthorized = $derived(failure?.status === 401);

	const visible = new VisibleProjects();
	const labels = new LabelIndexRead(() => visible.state);

	/** Reads the lists again, and with the projects their labels. */
	async function load(): Promise<void> {
		await Promise.all([
			...warehouseIds.map((warehouse) => fetchTables({ warehouse })),
			...readNamespaces(warehouseIds).map(({ read }) => read),
			visible.load(),
		]);
	}

	liveRead(
		commitTick,
		() => load(),
		() => warehouseIds.join(),
	);

	type Row = {
		ns: string;
		count: number;
		labels: Labels;
		attachments: Attachments;
		warehouse: string;
	};

	const allRows = $derived.by((): Row[] => {
		const m = new Map<string, number>();
		// Listed namespaces go in first, so that an empty one has a row.
		for (const ns of listing?.namespaces ?? []) m.set(ns, 0);
		for (const t of tables ?? [])
			for (const ns of namespacesAbove(t)) m.set(ns, (m.get(ns) ?? 0) + 1);
		return [...m.entries()]
			.map(([ns, count]): Row => ({
				ns,
				count,
				...labels.of('namespace', ns),
				warehouse: warehouseOf(ns),
			}))
			.sort((a, b) => a.ns.localeCompare(b.ns));
	});
	const rows = $derived(allRows.filter((r) => !labelFilter || labelFilter in r.labels));

	let dropOpen = $state(false);
	let dropTarget = $state<string | null>(null);
	/** Counts the openings; the dialog's key. */
	let dropOpening = $state(0);

	function openDrop(ns: string): void {
		dropTarget = ns;
		dropOpening += 1;
		banner = null;
		dropOpen = true;
	}

	let creating = $state(false);

	let sorting = $state<SortingState>([]);
	let globalFilter = $state('');
	const emptyMessage = $derived.by(() => {
		if (globalFilter.trim())
			return `No namespace here matches “${globalFilter.trim()}”${labelFilter ? ` and carries the label ${labelFilter}` : ''}.`;
		return labelFilter
			? `No namespace you can see carries the label ${labelFilter}.`
			: 'No namespaces visible to you in this project. The list holds only the namespaces you have access to: ask a project admin for access, or create one in a warehouse you can write to.';
	});
	let pagination = $state<PaginationState>({ pageIndex: 0, pageSize: 10 });

	let drawerOpen = $state(false);
	let drawerRow = $state<Row | null>(null);
	function openDrawer(row: Row): void {
		drawerRow = row;
		drawerOpen = true;
	}

	const columns: ColumnDef<Row>[] = [
		{
			id: 'namespace',
			accessorKey: 'ns',
			header: ({ column }) =>
				renderComponent(DataTableHeaderButton, {
					label: 'Namespace',
					sorted: column.getIsSorted(),
					onclick: column.getToggleSortingHandler(),
				}),
			cell: ({ row }) => renderSnippet(nsCell, row.original),
		},
		{
			id: 'labels',
			accessorFn: (r) => labelChips(r.labels).join(' '),
			header: ({ column }) =>
				renderComponent(DataTableHeaderButton, {
					label: 'Labels',
					sorted: column.getIsSorted(),
					onclick: column.getToggleSortingHandler(),
				}),
			cell: ({ row }) => renderSnippet(labelsCell, row.original),
			meta: { headerClass: 'w-40' },
		},
		{
			id: 'warehouse',
			accessorKey: 'warehouse',
			header: ({ column }) =>
				renderComponent(DataTableHeaderButton, {
					label: 'Warehouse',
					sorted: column.getIsSorted(),
					onclick: column.getToggleSortingHandler(),
				}),
			cell: ({ row }) => renderSnippet(warehouseCell, row.original),
			meta: { headerClass: 'w-40' },
		},
		{
			id: 'tables',
			accessorKey: 'count',
			header: ({ column }) =>
				renderComponent(DataTableHeaderButton, {
					label: 'Tables',
					sorted: column.getIsSorted(),
					onclick: column.getToggleSortingHandler(),
				}),
			meta: { headerClass: 'w-24', cellClass: 'tabular-nums' },
		},
		{
			id: 'actions',
			header: '',
			cell: ({ row }) => renderSnippet(actionsCell, row.original),
			meta: { headerClass: 'w-20', cellClass: 'text-right' },
		},
	];

	const table = createSvelteTable({
		get data() {
			return rows;
		},
		columns,
		state: {
			get sorting() {
				return sorting;
			},
			get globalFilter() {
				return globalFilter;
			},
			get pagination() {
				return pagination;
			},
		},
		onSortingChange: (u) => (sorting = typeof u === 'function' ? u(sorting) : u),
		onGlobalFilterChange: (u) => (globalFilter = typeof u === 'function' ? u(globalFilter) : u),
		onPaginationChange: (u) => (pagination = typeof u === 'function' ? u(pagination) : u),
		getCoreRowModel: getCoreRowModel(),
		getSortedRowModel: getSortedRowModel(),
		getFilteredRowModel: getFilteredRowModel(),
		getPaginationRowModel: getPaginationRowModel(),
	});

	// Creating a namespace is a permission on its warehouse, dropping one is a permission on the namespace.
	const DROP = 'can_delete';
	const CREATE = 'can_create_namespace';
	const shown = $derived(
		table
			.getRowModel()
			.rows.filter((r) => active.includes(r.original.warehouse))
			.map((r) => r.original.ns),
	);
	$effect(() => {
		// Asked once the rows are known, so that a page is one question.
		if (tables === null) return;
		judge([
			...active.map((id) => ({ kind: 'warehouse' as const, id, relations: [CREATE] })),
			...shown.map((id) => ({ kind: 'namespace' as const, id, relations: [DROP] })),
		]);
	});
	const createGates = $derived(active.map((id) => gateOf({ kind: 'warehouse', id }, CREATE)));
	const creatable = $derived(active.filter((_, i) => createGates[i]?.state === 'allowed'));
	const dropGates = $derived(
		new Map(shown.map((id) => [id, gateOf({ kind: 'namespace', id }, DROP)])),
	);
</script>

{#snippet nsCell(row: Row)}
	<Link class="text-foreground underline underline-offset-2" href={namespaceHref(project, row.ns)}
		>{pathInWarehouse(row.ns)}</Link
	>
{/snippet}
{#snippet labelsCell(row: Row)}
	<LabelChips labels={row.labels} attachments={row.attachments} />
{/snippet}
{#snippet warehouseCell(row: Row)}
	<Link
		class="text-foreground underline underline-offset-2"
		href={warehouseHref(project, row.warehouse)}
	>
		{row.warehouse}
	</Link>
{/snippet}
{#snippet actionsCell(row: Row)}
	{#if dropGates.get(row.ns)?.state === 'allowed'}<Button
			variant="ghost"
			size="xs"
			class="text-muted-foreground hover:text-destructive"
			aria-label={`Drop namespace ${pathInWarehouse(row.ns)}`}
			disabled={busy}
			onclick={() => openDrop(row.ns)}
		>
			<Trash2 size={12} /> Drop
		</Button>{/if}
{/snippet}

<div class="min-w-0">
	<header class="mb-4 flex flex-wrap items-baseline gap-3">
		<span class="text-muted-foreground text-sm">The namespaces you may see in this project.</span>
		{#if creatable.length > 0}
			<Button class="ml-auto" onclick={() => (creating = true)}>
				<Plus size={12} /> New namespace
			</Button>
		{/if}
	</header>

	<NamespaceCreateForm
		open={creating && !unauthorized && creatable.length > 0}
		onclose={() => (creating = false)}
		warehouses={creatable}
		bind:busy
		onresult={(next) => (banner = next)}
		onchanged={load}
	/>

	{#if tables !== null && listing !== undefined && listing.unread.length > 0}
		<Alert.Root variant="warning" size="sm" class="mb-3 text-sm" data-testid="namespaces-partial">
			{#each listing.unread as u (u.warehouse)}
				<Alert.Description>
					The namespaces of warehouse <strong>{u.warehouse}</strong> could not be listed ({u.reason}),
					so an empty namespace in it may be missing here.
				</Alert.Description>
			{/each}
		</Alert.Root>
	{/if}
	{#if banner}
		<Alert.Root
			live={banner.tone === 'ok' ? 'polite' : 'assertive'}
			variant={banner.tone === 'ok' ? 'success' : 'destructive'}
			size="sm"
			class="mb-3 text-sm"
		>
			<Alert.Title>{banner.text}</Alert.Title>
		</Alert.Root>
	{/if}

	{#if unauthorized}
		<Alert.Root variant="warning" size="sm" class="text-sm">
			<Alert.Title>
				You are signed out. <a
					class="underline"
					href={resolve(`auth/login?redirect=${encodeURIComponent(page.url.pathname)}`)}>Sign in</a
				> to see the namespaces.
			</Alert.Title>
		</Alert.Root>
	{:else if failure}
		<ReadFailed what="The namespaces" {failure} onretry={() => void load()} />
	{:else}
		<div class="mb-2.5 flex flex-wrap items-center gap-2">
			<DataTableTextFilter bind:value={globalFilter} placeholder="Search namespaces…" />
			<LabelFilter value={labelFilter} names={labels.names} onchange={onlabelchange} />
		</div>
		<WriteGateNote gates={[...createGates, ...dropGates.values()]} />
		{#if labels.state.kind === 'ready'}
			<LabelIndexNotice failures={labels.state.failures} filtering={labelFilter !== ''} />
		{/if}
		<DataTable
			{table}
			loading={tables === null || (labelFilter !== '' && labels.state.kind === 'loading')}
			{emptyMessage}
			onrowclick={openDrawer}
		/>
	{/if}
</div>

<RowDrawer
	bind:open={drawerOpen}
	title={drawerRow ? catalogPath(drawerRow.ns) : ''}
	description="This namespace’s entry in the catalog."
>
	{#if drawerRow}
		<dl class="m-0 grid grid-cols-[max-content_1fr] gap-x-3.5 gap-y-1.5 text-sm">
			<dt class="text-muted-foreground">Namespace id</dt>
			<dd class="m-0 font-mono break-all">
				{drawerRow.ns}<CopyButton value={drawerRow.ns} label="namespace id" />
			</dd>
			<dt class="text-muted-foreground">Warehouse</dt>
			<dd class="m-0">{drawerRow.warehouse}</dd>
			<dt class="text-muted-foreground">Labels</dt>
			<dd class="m-0">
				<LabelChips labels={drawerRow.labels} attachments={drawerRow.attachments} />
			</dd>
			<dt class="text-muted-foreground">Tables</dt>
			<dd class="m-0 tabular-nums">{drawerRow.count}</dd>
		</dl>
		<div class="flex gap-2">
			<Button variant="secondary" size="sm" href={namespaceHref(project, drawerRow.ns)}
				>Open detail</Button
			>
		</div>
	{/if}
</RowDrawer>

{#if dropTarget !== null}
	{#key dropOpening}
		<NamespaceDropDialog
			bind:open={dropOpen}
			{project}
			ns={dropTarget}
			bind:busy
			onchanged={load}
			ondone={() => (dropTarget = null)}
		/>
	{/key}
{/if}
