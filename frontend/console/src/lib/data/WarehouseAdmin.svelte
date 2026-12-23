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
	import type { ApiFailure } from '#lib/api/client.ts';
	import ReadFailed from '#lib/ReadFailed.svelte';
	import { writeFailed } from '#lib/write-failed.ts';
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

	const read = $derived(fetchWarehouses());
	const answer = $derived(read.current);
	const warehouses = $derived(answer?.ok ? answer.data : null);
	const failure = $derived(answer?.ok === false ? answer : null);
	const unauthorized = $derived(failure?.status === 401);
	let busy = $state(false);
	let banner = $state<{ tone: 'ok' | 'fail'; text: string } | null>(null);

	/** Settles once the list has been read again. */
	async function load(): Promise<void> {
		await fetchWarehouses();
	}

	// A change to a warehouse makes no commit, so the commit feed does not report it. Only an estate admin may read the
	// control feed; anyone else sees another person's change when the page is opened again.
	liveRead(controlTick, () => load());

	function fail(failure: ApiFailure, act: string, maybe: string): void {
		banner = {
			tone: 'fail',
			text: writeFailed(
				// The catalog answers a refused change 404, so that it does not tell whether the warehouse exists.
				failure.status === 404 ? { ...failure, status: 403 } : failure,
				{ act, maybe, rule: 'only an admin of the project may' },
			),
		};
	}

	async function provisioned(w: Warehouse): Promise<void> {
		banner = { tone: 'ok', text: `Created the warehouse ${w.id}, on ${w.root_uri}.` };
		await load();
	}

	async function setActive(id: string, active: boolean): Promise<void> {
		if (busy) return;
		busy = true;
		banner = null;
		try {
			const res = await setWarehouseActive({ id, active });
			const verb = active ? 'activate' : 'deactivate';
			if (res.ok) await load();
			else fail(res, `${verb} this warehouse`, `it may have been ${verb}d`);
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
	{:else if failure}
		<ReadFailed what="The warehouses" {failure} onretry={() => void read.refresh()} />
	{:else}
		<div class="mb-2.5 flex items-center gap-2">
			<DataTableTextFilter bind:value={globalFilter} placeholder="Search warehouses…" />
		</div>
		<DataTable
			table={whTable}
			loading={warehouses === null}
			emptyMessage={globalFilter.trim()
				? `No warehouse here matches “${globalFilter.trim()}”.`
				: `No warehouses visible to you in this project. The list holds only the warehouses you have access to: ask a project admin for access${mayChange ? ', or provision one below' : ''}.`}
			onrowclick={openDrawer}
		/>

		<WriteGateNote gates={gates.all} />
		{#if mayChange}
			<WarehouseProvision
				{project}
				bind:busy
				onstart={() => (banner = null)}
				onprovisioned={provisioned}
				onfailed={(failure) =>
					fail(failure, 'create a warehouse in this project', 'it may have been created')}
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
