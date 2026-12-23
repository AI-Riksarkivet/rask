<script lang="ts">
	// A project's namespaces. The rows come from two reads: each warehouse's listing, which has the empty namespaces but
	// only its first level, and its tables, which has the nested ones that hold a table.
	import {
		DataTable,
		renderSnippet,
		sortableHeader,
		type ColumnDef,
	} from '@ui-kit/core/data-table';
	import { Plus } from '@lucide/svelte';
	import * as Alert from '@ui-kit/core/alert';
	import { Button } from '@ui-kit/core/button';
	import { goto } from '$app/navigation';
	import { resolve } from '$app/paths';
	import { page } from '$app/state';
	import { fetchTables } from './remote/catalog.api';
	import NamespaceCreateForm from './NamespaceCreateForm.svelte';
	import type { ProjectSummary } from '#lib/catalog.ts';
	import { joinNamespaces, joinTables, readNamespaces } from './warehouse-lists.ts';
	import Link from '#lib/Link.svelte';
	import { fadeEdges } from '#lib/list/fade-edges.ts';
	import FilterMenu from '#lib/list/FilterMenu.svelte';
	import ListBar from '#lib/list/ListBar.svelte';
	import { headActions } from '#lib/list/list-head.svelte.ts';
	import { listTable } from '#lib/list/list-table.svelte.ts';
	import { ListView } from '#lib/list/list-view.svelte.ts';
	import { plainClicksOnly } from '#lib/list/plain-clicks.ts';
	import ReadFailed from '#lib/ReadFailed.svelte';
	import { namespaceHref, warehouseHref } from '#lib/scope.ts';
	import { VisibleProjects } from './project-index.svelte.ts';
	import { LabelIndexRead } from './label-index.svelte.ts';
	import { labelFilter, labelsInWords } from './label-filter.ts';
	import LabelChips from './LabelChips.svelte';
	import LabelIndexNotice from './LabelIndexNotice.svelte';
	import { labelChips, type Attachments, type Labels } from './labels.ts';
	import { commitTick, liveRead } from '#lib/live/tick.svelte.ts';
	import { namespacesAbove, warehouseOf } from '#lib/api/identifiers.ts';
	import { catalogPath, pathInWarehouse } from '#lib/catalog-trail.ts';
	import { gateOf, judge } from '#lib/remote/my-permissions.svelte.ts';

	let {
		project,
		warehouses,
	}: {
		project: string;
		/** The project's. */
		warehouses: ProjectSummary['warehouses'];
	} = $props();

	const view = new ListView();

	const warehouseIds = $derived(warehouses.map((w) => w.id));
	/** A deactivated warehouse refuses every create in it. */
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

	const all = $derived.by((): Row[] => {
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
	const wantedLabels = $derived(view.picks('label'));
	/** Until the labels are read, which namespaces carry one is not known, and neither is how many. */
	const reading = $derived(
		tables === null || (wantedLabels.length > 0 && labels.state.kind === 'loading'),
	);
	const rows = $derived(
		all.filter((r) => wantedLabels.length === 0 || wantedLabels.some((name) => name in r.labels)),
	);

	const emptyMessage = $derived.by(() => {
		if (view.q)
			return `No namespace here matches “${view.q}”${wantedLabels.length > 0 ? ` and carries ${labelsInWords(wantedLabels)}` : ''}.`;
		return wantedLabels.length > 0
			? `No namespace you can see carries ${labelsInWords(wantedLabels)}.`
			: 'No namespaces visible to you in this project. The list holds only the namespaces you have access to: ask a project admin for access, or create one in a warehouse you can write to.';
	});

	const COLUMNS: ColumnDef<Row>[] = [
		{
			id: 'namespace',
			accessorKey: 'ns',
			header: sortableHeader('Namespace'),
			cell: ({ row }) => renderSnippet(nsCell, row.original),
		},
		{
			id: 'warehouse',
			accessorKey: 'warehouse',
			header: sortableHeader('Warehouse'),
			cell: ({ row }) => renderSnippet(warehouseCell, row.original),
			meta: { headerClass: 'w-48' },
		},
		{
			id: 'tables',
			accessorKey: 'count',
			enableGlobalFilter: false,
			sortDescFirst: false,
			header: sortableHeader('Tables'),
			meta: { headerClass: 'w-28 text-right', cellClass: 'text-right tabular-nums' },
		},
		{
			id: 'labels',
			accessorFn: (r) => labelChips(r.labels).join(' '),
			header: sortableHeader('Labels'),
			cell: ({ row }) => renderSnippet(labelsCell, row.original),
			meta: { headerClass: 'w-56' },
		},
	];
	const table = listTable({ view, rows: () => rows, columns: () => COLUMNS });

	const CREATE = 'can_create_namespace';
	$effect(() => {
		judge(active.map((id) => ({ kind: 'warehouse' as const, id, relations: [CREATE] })));
	});
	const createGates = $derived(active.map((id) => gateOf({ kind: 'warehouse', id }, CREATE)));
	const creatable = $derived(active.filter((_, i) => createGates[i] === 'allowed'));

	let creating = $state(false);
	headActions(() => newNamespace);

	function open(row: Row): void {
		// eslint-disable-next-line svelte/no-navigation-without-resolve -- an href #lib/scope.ts resolved
		void goto(namespaceHref(project, row.ns));
	}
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
{#snippet newNamespace()}
	{#if creatable.length > 0}
		<Button onclick={() => (creating = true)}><Plus aria-hidden="true" /> New namespace</Button>
	{/if}
{/snippet}
{#snippet filterMenu()}
	<FilterMenu {view} filters={[labelFilter(labels.names)]} />
{/snippet}

<div class="min-w-0">
	<NamespaceCreateForm
		open={creating && !unauthorized && creatable.length > 0}
		onclose={() => (creating = false)}
		warehouses={creatable}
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
		<ListBar
			{view}
			noun="namespace"
			kept={table.getFilteredRowModel().rows.length}
			total={reading || listing === undefined ? null : all.length}
			filters={filterMenu}
		/>
		{#if labels.state.kind === 'ready'}
			<LabelIndexNotice failures={labels.state.failures} filtering={wantedLabels.length > 0} />
		{/if}
		<div {@attach fadeEdges} {@attach plainClicksOnly}>
			<DataTable
				{table}
				loading={reading}
				refreshing={tableReads.some((read) => read.loading) ||
					namespaceReads.some(({ read }) => read.loading)}
				{emptyMessage}
				onrowclick={open}
				rowLabel={(row) => `Open namespace ${catalogPath(row.ns)}`}
			/>
		</div>
	{/if}
</div>
