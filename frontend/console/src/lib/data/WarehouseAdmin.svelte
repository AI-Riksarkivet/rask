<script lang="ts">
	import Link from '#lib/Link.svelte';
	// A project's warehouses (the Warehouses tab of its Overview) — the #3-A control plane: provisioned warehouses (bucket-per-warehouse
	// physical tenancy), the activate/deactivate lifecycle, and provisioning. Reads are
	// session-forwarded; writes are project-admin gated by the catalog (can_create_warehouse /
	// can_administer) — a non-admin sees the denial banner, never a silent no-op. A warehouse git
	// declares offers no lifecycle control (its doors refuse them). The estate's own warehouse belongs to
	// no project and is listed in none.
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
	} from '@riksarkivet/ui/data-table';
	import { Warehouse as WarehouseIcon } from '@lucide/svelte';
	import * as Alert from '@riksarkivet/ui/alert';
	import { Badge } from '@riksarkivet/ui/badge';
	import { resolve } from '$app/paths';
	import { page } from '$app/state';
	import type { Warehouse } from './catalog';
	import { fetchWarehouses, setWarehouseActive } from './remote/warehouses.api';
	import DeclaredInGit, { declaredInGit, DECLARED_IN_GIT_REASON } from './DeclaredInGit.svelte';
	import { warehouseHref } from '#lib/scope.ts';
	import RowDrawer from './RowDrawer.svelte';
	import WarehouseDeleteDialog from './WarehouseDeleteDialog.svelte';
	import WarehouseProvision from './WarehouseProvision.svelte';
	import { Button } from '@riksarkivet/ui/button';
	import { controlTick, liveRead } from '#lib/live/tick.svelte.ts';

	type Row = Warehouse;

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

	// The CONTROL cursor, not the commit one, and this is the surface that shows why the distinction is
	// real: provisioning or deactivating a warehouse writes no dataset and therefore announces no commit,
	// so the commit cursor would never move for any of it. Warehouse lifecycle is a catalog
	// control-plane change, so that is the feed that reports it.
	//
	// The control feed is estate-admin gated (`can_observe_events` on the FGA root) while these READS are
	// open to any signed-in user, so a non-admin simply never ticks: they get the initial read plus the
	// re-read every mutation below already performs. That is the honest degradation — a non-admin cannot
	// change any of this, and the writes are project-admin gated anyway.
	liveRead(controlTick, () => load());

	function fail(status: number, detail: string): void {
		if (status === 401) banner = { tone: 'fail', text: 'Sign in to change a warehouse.' };
		else if (status === 403 || status === 404)
			// The lifecycle ops hide existence from non-admins (a denied deactivate is a 404, not a 403),
			// so both map to the same admin-required message; the catalog's own words follow, as a 403
			// for a git-declared warehouse names git.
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

	async function toggleActive(w: Warehouse): Promise<void> {
		if (busy) return;
		busy = true;
		banner = null;
		try {
			const res = await setWarehouseActive({ id: w.id, active: w.status !== 'active' });
			if (res.ok) await load();
			else fail(res.status, res.detail);
		} finally {
			busy = false;
		}
	}

	// ── the DataTable (goal cond 4): sortable/searchable warehouse rows, id linking into the
	// hierarchy's warehouse page, the activate/deactivate lifecycle action preserved. ──
	let sorting = $state<SortingState>([]);
	let globalFilter = $state('');
	let pagination = $state<PaginationState>({ pageIndex: 0, pageSize: 10 });

	// Goal cond 8: a row click opens the full-record drawer; a click on the link or a lifecycle button
	// is that control's (the data table leaves a click on a control to the control).
	let drawerOpen = $state(false);
	let drawerRow = $state<Row | null>(null);
	function openDrawer(row: Row): void {
		drawerRow = row;
		drawerOpen = true;
	}

	// The destroy door. It gets its own dialog rather than a banner-confirm because its three opt-ins
	// (cascade / purge_bucket / force) each need to be argued for separately — see
	// `WarehouseDeleteDialog`. The list re-reads on `ondeleted` for immediacy; the catalog also emits a
	// `warehouse_deleted` control event, so the `liveRead(controlTick, …)` above re-reads every OTHER
	// open warehouse list on the estate too.
	// The dialog is mounted once per opening (`deleteOpening` counts them), so a refusal, the namespaces
	// it names and every opt-in belong to that opening alone, whichever warehouse the next one targets.
	let deleteOpen = $state(false);
	let deleteRow = $state<Warehouse | null>(null);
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
			header: sortableHeader('id'),
			cell: ({ row }) => renderSnippet(idCell, row.original),
		},
		{
			id: 'bucket',
			accessorFn: (w) => w.bucket,
			header: sortableHeader('bucket'),
			cell: ({ row }) => renderSnippet(bucketCell, row.original),
			meta: { cellClass: 'font-mono' },
		},
		{
			id: 'status',
			accessorFn: (w) => w.status,
			header: sortableHeader('status'),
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

	/** The project whose warehouses are listed. A warehouse names its project, so narrowing needs no
	 *  other read; it is a view over the rows the catalog answered, not a boundary. */
	let { project }: { project: string } = $props();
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
		<Link
			class="text-foreground font-mono no-underline hover:underline"
			href={warehouseHref(project, w.id)}>{w.id}</Link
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
	<Badge variant={w.status === 'active' ? 'success' : 'warning'}>{w.status}</Badge>
{/snippet}
{#snippet actionsCell(w: Row)}
	<!-- A git-declared warehouse keeps its controls on screen, disabled, with the reason as their
	     description: the catalog refuses them, and offering what will be refused is the defect. -->
	{@const git = declaredInGit(w)}
	<Button
		variant="ghost"
		size="xs"
		disabled={busy || git}
		title={git ? DECLARED_IN_GIT_REASON : undefined}
		aria-describedby={git ? `git-${w.id}` : undefined}
		onclick={() => toggleActive(w)}
	>
		{w.status === 'active' ? 'deactivate' : 'activate'}
	</Button>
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
		delete
	</Button>
{/snippet}

<div class="min-w-0">
	<header class="mb-4 flex flex-wrap items-baseline gap-2.5">
		<WarehouseIcon size={16} class="self-center" />
		<h2 class="text-xl">Warehouses</h2>
		<span class="text-muted-foreground text-sm"
			>The warehouses you may see in this project, one bucket each. A project admin provisions them.</span
		>
	</header>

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
			emptyMessage="No warehouses visible to you in this project. The list holds only the warehouses you have access to: ask a project admin for access, or provision one below."
			onrowclick={openDrawer}
		/>

		<WarehouseProvision
			{project}
			bind:busy
			onstart={() => (banner = null)}
			onprovisioned={provisioned}
			onfailed={fail}
		/>
	{/if}
</div>

<RowDrawer
	bind:open={drawerOpen}
	title={drawerRow?.id ?? ''}
	description="This warehouse’s entry in the catalog."
>
	{#if drawerRow}
		<dl class="m-0 grid grid-cols-[max-content_1fr] gap-x-3.5 gap-y-1.5 text-sm">
			<dt class="text-muted-foreground">warehouse id</dt>
			<dd class="m-0 font-mono break-all">{drawerRow.id}</dd>
			<dt class="text-muted-foreground">project</dt>
			<dd class="m-0">
				<a
					class="text-foreground font-mono"
					href={resolve('/projects/[project]', { project: encodeURIComponent(drawerRow.project) })}
					>{drawerRow.project}</a
				>
			</dd>
			<dt class="text-muted-foreground">bucket</dt>
			<dd class="m-0 font-mono break-all">{drawerRow.bucket}</dd>
			<dt class="text-muted-foreground">root uri</dt>
			<dd class="m-0 font-mono break-all">{drawerRow.root_uri}</dd>
			<dt class="text-muted-foreground">status</dt>
			<dd class="m-0">
				<Badge variant={drawerRow.status === 'active' ? 'success' : 'warning'}
					>{drawerRow.status}</Badge
				>
			</dd>
			<dt class="text-muted-foreground">created</dt>
			<dd class="m-0 font-mono">{drawerRow.created_at}</dd>
			{#if declaredInGit(drawerRow)}
				<dt class="text-muted-foreground">managed by</dt>
				<dd class="m-0"><DeclaredInGit /></dd>
			{/if}
		</dl>
		<div class="flex gap-2">
			<Button variant="outline" size="sm" href={warehouseHref(project, drawerRow.id)}
				>Open detail</Button
			>
		</div>
	{/if}
</RowDrawer>

{#key deleteOpening}
	<WarehouseDeleteDialog bind:open={deleteOpen} warehouse={deleteRow} ondeleted={() => load()} />
{/key}
