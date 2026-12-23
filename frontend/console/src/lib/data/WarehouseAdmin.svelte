<script lang="ts">
	// A project's warehouses, with the controls to provision, activate, deactivate and delete one, for a reader the
	// catalog allows them. A warehouse that git declares has its controls disabled, because the catalog refuses them.
	import Link from '#lib/Link.svelte';
	import ConfirmWrite from '#lib/ConfirmWrite.svelte';
	import {
		createSvelteTable,
		DataTable,
		DataTableTextFilter,
		getCoreRowModel,
		getFilteredRowModel,
		getPaginationRowModel,
		getSortedRowModel,
		renderSnippet,
		type ColumnDef,
		type PaginationState,
		type SortingState,
		sortableHeader,
	} from '@ui-kit/core/data-table';
	import * as Alert from '@ui-kit/core/alert';
	import { Badge } from '@ui-kit/core/badge';
	import { resolve } from '$app/paths';
	import { page } from '$app/state';
	import { capitalised } from '#lib/capitalised.ts';
	import type { Warehouse } from './catalog';
	import {
		fetchWarehouseCounts,
		fetchWarehouses,
		setWarehouseActive,
	} from './remote/warehouses.api';
	import { gatesFor } from '#lib/remote/my-permissions.svelte.ts';
	import WriteGateNote from '#lib/people/WriteGateNote.svelte';
	import { plural } from '#lib/plural.ts';
	import DeclaredInGit, { declaredInGit, DECLARED_IN_GIT_REASON } from './DeclaredInGit.svelte';
	import { warehouseHref } from '#lib/scope.ts';
	import RowDrawer from './RowDrawer.svelte';
	import WarehouseDeleteDialog from './WarehouseDeleteDialog.svelte';
	import WarehouseProvision from './WarehouseProvision.svelte';
	import { Button } from '@ui-kit/core/button';
	import { formatZoned } from '@ui-kit/core/utils';
	import { controlTick, liveRead } from '#lib/live/tick.svelte.ts';

	type Row = Warehouse;

	let { project }: { project: string } = $props();

	const gates = gatesFor(
		() => ({ kind: 'project', id: project }),
		['can_create_warehouse', 'can_administer'],
	);
	/** Whether the reader may provision, activate and deactivate a warehouse. */
	const mayChange = $derived(gates.may('can_create_warehouse'));
	const mayDelete = $derived(gates.may('can_administer'));

	let warehouses = $state<Warehouse[] | null>(null);
	let lastStatus = $state(0);
	let settled = $state(false);
	let busy = $state(false);
	let banner = $state<{ tone: 'ok' | 'fail'; text: string } | null>(null);

	const unauthorized = $derived(warehouses === null && lastStatus === 401);
	const offline = $derived(warehouses === null && settled && lastStatus !== 401);

	async function load(): Promise<void> {
		const res = await fetchWarehouses();
		settled = true;
		if (res.ok) {
			warehouses = res.data;
			lastStatus = 200;
		} else {
			lastStatus = res.status;
		}
	}

	// A change to a warehouse makes no commit, so the commit feed does not report it. Only an estate admin may read the
	// control feed; anyone else sees another person's change when the page is opened again.
	liveRead(controlTick, () => load());

	function fail(status: number, detail: string): void {
		if (status === 401) banner = { tone: 'fail', text: 'Sign in to change a warehouse.' };
		else if (status === 403 || status === 404)
			// The catalog answers a refused change 404, so that it does not tell whether the warehouse exists.
			banner = {
				tone: 'fail',
				text: `Denied: changing a warehouse needs the project admin role. ${detail}`.trim(),
			};
		else banner = { tone: 'fail', text: detail };
	}

	async function provisioned(w: Warehouse): Promise<void> {
		banner = { tone: 'ok', text: `warehouse ${w.id} provisioned (${w.root_uri})` };
		await load();
	}

	async function setActive(id: string, active: boolean): Promise<void> {
		if (busy) return;
		busy = true;
		banner = null;
		try {
			const res = await setWarehouseActive({ id, active });
			if (res.ok) await load();
			else fail(res.status, res.detail);
		} finally {
			busy = false;
		}
	}

	/** The warehouse whose deactivation is asked about. */
	let deactivating = $state.raw<Warehouse | null>(null);

	function toggleActive(w: Warehouse): void {
		if (w.status === 'active') deactivating = w;
		else void setActive(w.id, true);
	}

	let sorting = $state<SortingState>([]);
	let globalFilter = $state('');
	let pagination = $state<PaginationState>({ pageIndex: 0, pageSize: 10 });

	let drawerOpen = $state(false);
	let drawerRow = $state<Row | null>(null);
	function openDrawer(row: Row): void {
		drawerRow = row;
		drawerOpen = true;
	}

	let deleteOpen = $state(false);
	let deleteRow = $state<Warehouse | null>(null);
	/** Counts the openings; the dialog's key. */
	let deleteOpening = $state(0);
	function openDelete(row: Warehouse): void {
		deleteRow = row;
		deleteOpening += 1;
		deleteOpen = true;
	}

	const columns: ColumnDef<Row>[] = [
		{
			id: 'id',
			accessorKey: 'id',
			header: sortableHeader('Warehouse'),
			cell: ({ row }) => renderSnippet(idCell, row.original),
		},
		{
			id: 'bucket',
			accessorFn: (w) => w.bucket,
			header: sortableHeader('Bucket'),
			cell: ({ row }) => renderSnippet(bucketCell, row.original),
		},
		{
			id: 'status',
			accessorFn: (w) => w.status,
			header: sortableHeader('Status'),
			cell: ({ row }) => renderSnippet(statusCell, row.original),
			meta: { headerClass: 'w-28' },
		},
		{
			id: 'actions',
			header: '',
			cell: ({ row }) => renderSnippet(actionsCell, row.original),
			meta: { headerClass: 'w-44', cellClass: 'text-right' },
		},
	];

	const shown = $derived((warehouses ?? []).filter((w) => w.project === project));

	const whTable = createSvelteTable({
		get data() {
			return shown;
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
</script>

{#snippet idCell(w: Row)}
	<span class="inline-flex items-center gap-1.5">
		<Link class="text-foreground underline underline-offset-2" href={warehouseHref(project, w.id)}
			>{w.id}</Link
		>
		{#if declaredInGit(w)}
			<DeclaredInGit id={`git-${w.id}`} />
		{/if}
	</span>
{/snippet}
{#snippet bucketCell(w: Row)}
	{w.bucket}
{/snippet}
{#snippet statusCell(w: Row)}
	<Badge variant={w.status === 'active' ? 'success' : 'warning'}>{capitalised(w.status)}</Badge>
{/snippet}
{#snippet actionsCell(w: Row)}
	{@const git = declaredInGit(w)}
	{#if mayChange}
		<Button
			variant="ghost"
			size="xs"
			disabled={busy || git}
			title={git ? DECLARED_IN_GIT_REASON : undefined}
			aria-describedby={git ? `git-${w.id}` : undefined}
			onclick={() => toggleActive(w)}
		>
			{w.status === 'active' ? 'Deactivate' : 'Activate'}
		</Button>
	{/if}
	{#if mayDelete}
		<Button
			variant="ghost"
			size="xs"
			class="text-destructive"
			disabled={busy || git}
			title={git ? DECLARED_IN_GIT_REASON : undefined}
			aria-describedby={git ? `git-${w.id}` : undefined}
			aria-label={`Delete warehouse ${w.id}`}
			onclick={() => openDelete(w)}
		>
			Delete
		</Button>
	{/if}
{/snippet}

<div class="min-w-0">
	<p class="text-muted-foreground mb-4 text-sm">
		The warehouses you may see in this project, one bucket each. A project admin provisions them.
	</p>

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
				> to see the warehouses.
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
		<div class="mb-2.5 flex items-center gap-2">
			<DataTableTextFilter bind:value={globalFilter} placeholder="Search warehouses…" />
		</div>
		<DataTable
			table={whTable}
			loading={warehouses === null}
			emptyMessage={`No warehouses visible to you in this project. The list holds only the warehouses you have access to: ask a project admin for access${mayChange ? ', or provision one below' : ''}.`}
			onrowclick={openDrawer}
		/>

		<WriteGateNote gates={gates.all} />
		{#if mayChange}
			<WarehouseProvision
				{project}
				bind:busy
				onstart={() => (banner = null)}
				onprovisioned={provisioned}
				onfailed={fail}
			/>
		{/if}
	{/if}
</div>

<ConfirmWrite
	bind:about={deactivating}
	title={({ id }) => `Deactivate warehouse ${id}?`}
	actionLabel={() => 'Deactivate'}
	{busy}
	onconfirm={({ id }) => setActive(id, false)}
>
	{#snippet children({ id })}
		{@const counts = fetchWarehouseCounts({ warehouse: id })}
		Until someone activates it again, the catalog refuses every read and write of what is in it{#if counts.current?.ok}:
			{plural(counts.current.data.tables, 'table')} in {plural(counts.current.data.namespaces, 'namespace')}{/if}. A storage credential it has given out works until it expires. Its data and its grants stay.
	{/snippet}
</ConfirmWrite>

<RowDrawer
	bind:open={drawerOpen}
	title={drawerRow?.id ?? ''}
	description="This warehouse’s entry in the catalog."
>
	{#if drawerRow}
		<dl class="m-0 grid grid-cols-[max-content_1fr] gap-x-3.5 gap-y-1.5 text-sm">
			<dt class="text-muted-foreground">Warehouse id</dt>
			<dd class="m-0 break-all">{drawerRow.id}</dd>
			<dt class="text-muted-foreground">Project</dt>
			<dd class="m-0">
				<a
					class="text-foreground underline underline-offset-2"
					href={resolve('/projects/[project]', { project: encodeURIComponent(drawerRow.project) })}
					>{drawerRow.project}</a
				>
			</dd>
			<dt class="text-muted-foreground">Bucket</dt>
			<dd class="m-0 break-all">{drawerRow.bucket}</dd>
			<dt class="text-muted-foreground">Address</dt>
			<dd class="m-0 font-mono break-all">{drawerRow.root_uri}</dd>
			<dt class="text-muted-foreground">Status</dt>
			<dd class="m-0">
				<Badge variant={drawerRow.status === 'active' ? 'success' : 'warning'}
					>{capitalised(drawerRow.status)}</Badge
				>
			</dd>
			<dt class="text-muted-foreground">Created</dt>
			<dd class="m-0 tabular-nums">{formatZoned(drawerRow.created_at)}</dd>
			{#if declaredInGit(drawerRow)}
				<dt class="text-muted-foreground">Managed by</dt>
				<dd class="m-0"><DeclaredInGit /></dd>
			{/if}
		</dl>
		<div class="flex gap-2">
			<Button variant="secondary" size="sm" href={warehouseHref(project, drawerRow.id)}
				>Open detail</Button
			>
		</div>
	{/if}
</RowDrawer>

{#key deleteOpening}
	<WarehouseDeleteDialog bind:open={deleteOpen} warehouse={deleteRow} ondeleted={() => load()} />
{/key}
