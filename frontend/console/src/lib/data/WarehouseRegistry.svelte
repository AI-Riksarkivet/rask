<script lang="ts">
	// A project's warehouses, with the control to create one for a reader who may.
	import {
		DataTable,
		renderSnippet,
		sortableHeader,
		type ColumnDef,
	} from '@ui-kit/core/data-table';
	import * as Alert from '@ui-kit/core/alert';
	import { Badge } from '@ui-kit/core/badge';
	import { Button } from '@ui-kit/core/button';
	import { Plus } from '@lucide/svelte';
	import { goto } from '$app/navigation';
	import { resolve } from '$app/paths';
	import { page } from '$app/state';
	import { capitalised } from '#lib/capitalised.ts';
	import Link from '#lib/Link.svelte';
	import { fadeEdges } from '#lib/list/fade-edges.ts';
	import { headActions } from '#lib/list/list-head.svelte.ts';
	import { listTable } from '#lib/list/list-table.svelte.ts';
	import { ListView } from '#lib/list/list-view.svelte.ts';
	import { plainClicksOnly } from '#lib/list/plain-clicks.ts';
	import ListBar from '#lib/list/ListBar.svelte';
	import { controlTick, liveRead } from '#lib/live/tick.svelte.ts';
	import ReadFailed from '#lib/ReadFailed.svelte';
	import { gatesFor } from '#lib/remote/my-permissions.svelte.ts';
	import { warehouseHref } from '#lib/scope.ts';
	import type { Warehouse } from './catalog';
	import DeclaredInGit, { declaredInGit } from './DeclaredInGit.svelte';
	import { fetchWarehouses } from './remote/warehouses.api';
	import { daysInWords } from './trash.ts';
	import WarehouseCreateDialog from './WarehouseCreateDialog.svelte';
	import WarehouseHolds from './WarehouseHolds.svelte';

	let { project }: { project: string } = $props();

	const view = new ListView();
	const gates = gatesFor(() => ({ kind: 'project', id: project }), ['can_create_warehouse']);
	const mayCreate = $derived(gates.may('can_create_warehouse'));

	const read = $derived(fetchWarehouses());
	const answer = $derived(read.current);
	const warehouses = $derived(answer?.ok ? answer.data : null);
	const failure = $derived(answer?.ok === false ? answer : null);
	const rows = $derived((warehouses ?? []).filter((w) => w.project === project));

	// A change to a warehouse makes no commit, so the commit feed does not report it. Only an estate admin may read the
	// control feed; anyone else sees another person's change when the page is opened again.
	liveRead(controlTick, async () => void (await fetchWarehouses()));

	const dropped = ({ effective_delete_profile: { mode, grace_days } }: Warehouse): string =>
		mode === 'soft' ? `Kept for ${daysInWords(grace_days ?? 0)}` : 'Deleted at once';

	const COLUMNS: ColumnDef<Warehouse>[] = [
		{
			id: 'warehouse',
			accessorKey: 'id',
			header: sortableHeader('Warehouse'),
			cell: ({ row }) => renderSnippet(idCell, row.original),
		},
		{
			id: 'holds',
			header: 'Holds',
			cell: ({ row }) => renderSnippet(holdsCell, row.original),
			meta: { cellClass: 'tabular-nums' },
		},
		{ id: 'bucket', accessorKey: 'bucket', header: sortableHeader('Bucket') },
		{
			id: 'dropped',
			accessorFn: dropped,
			enableGlobalFilter: false,
			header: sortableHeader('Dropped things'),
		},
		{
			id: 'status',
			accessorKey: 'status',
			enableGlobalFilter: false,
			header: sortableHeader('Status'),
			cell: ({ row }) => renderSnippet(statusCell, row.original),
			meta: { headerClass: 'w-32' },
		},
	];
	const table = listTable({ view, rows: () => rows, columns: () => COLUMNS });

	let creating = $state(false);
	headActions(() => newWarehouse);

	function open(row: Warehouse): void {
		// eslint-disable-next-line svelte/no-navigation-without-resolve -- an href #lib/scope.ts resolved
		void goto(warehouseHref(project, row.id));
	}
</script>

{#snippet idCell(w: Warehouse)}
	<span class="flex flex-wrap items-center gap-x-1.5 gap-y-1">
		<Link class="text-foreground underline underline-offset-2" href={warehouseHref(project, w.id)}
			>{w.id}</Link
		>
		{#if declaredInGit(w)}<DeclaredInGit />{/if}
	</span>
{/snippet}
{#snippet holdsCell(w: Warehouse)}
	<span class="whitespace-normal"><WarehouseHolds warehouse={w.id} /></span>
{/snippet}
{#snippet statusCell(w: Warehouse)}
	{#if w.status === 'active'}Active{:else}<Badge variant="warning">{capitalised(w.status)}</Badge>{/if}
{/snippet}

{#snippet newWarehouse()}
	{#if mayCreate}
		<Button onclick={() => (creating = true)}><Plus aria-hidden="true" /> New warehouse</Button>
	{/if}
{/snippet}

<div class="min-w-0">
	{#if failure?.status === 401}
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
		<ListBar
			{view}
			noun="warehouse"
			kept={table.getFilteredRowModel().rows.length}
			total={warehouses === null ? null : rows.length}
		/>
		<div {@attach fadeEdges} {@attach plainClicksOnly}>
			<DataTable
				{table}
				loading={warehouses === null}
				refreshing={read.loading}
				emptyMessage={view.q
					? `No warehouse here matches “${view.q}”.`
					: `No warehouses visible to you in this project. The list holds only the warehouses you have access to: ask a project admin for access${mayCreate ? ', or create one' : ''}.`}
				onrowclick={open}
				rowLabel={(w) => `Open warehouse ${w.id}`}
			/>
		</div>
	{/if}
</div>

{#if mayCreate}
	<WarehouseCreateDialog
		bind:open={creating}
		{project}
		taken={(warehouses ?? []).map(({ id }) => id)}
	/>
{/if}
