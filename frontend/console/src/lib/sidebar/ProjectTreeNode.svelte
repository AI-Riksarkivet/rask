<script lang="ts">
	import Link from '#lib/Link.svelte';
	// One warehouse or namespace of the project's tree: a link to its page and a control that opens it.
	// Opening reads its children then, and not before: its namespaces (the spec's ListNamespaces on its
	// id) and, for a namespace, its tables (ListTables). A node that holds the page on screen opens by
	// itself; the reader's own choice holds once made.
	import { ChevronRight, Database } from '@lucide/svelte';
	import * as Sidebar from '@riksarkivet/ui/sidebar';
	import { useSidebar } from '@riksarkivet/ui/sidebar';
	import { childId, leafSegment } from '#lib/api/identifiers.ts';
	import { fetchWarehouseNamespaces } from '#lib/data/remote/warehouses.api.ts';
	import { namespaceTables } from '#lib/remote/warehouses.api.ts';
	import { namespaceHref, tableHref, warehouseHref } from '#lib/scope.ts';
	import Self from './ProjectTreeNode.svelte';
	import { failedRead } from './tree.ts';

	let {
		project,
		kind,
		id,
		current,
	}: {
		project: string;
		kind: 'warehouse' | 'namespace';
		id: string;
		/** The id of the object the page shows, or null. */
		current: string | null;
	} = $props();

	const sidebar = useSidebar();
	/** The mobile sheet closes once the reader picks a page in it. */
	function picked(): void {
		if (sidebar.isMobile) sidebar.setOpenMobile(false);
	}

	const holdsCurrent = $derived(current !== null && current.startsWith(childId(id, '')));
	let chosen = $state<boolean | null>(null);
	const open = $derived(chosen ?? holdsCurrent);
	const name = $derived(leafSegment(id));
	const href = $derived(
		kind === 'warehouse' ? warehouseHref(project, id) : namespaceHref(project, id),
	);

	// Read only once open: a closed node costs nothing.
	const children = $derived(open ? fetchWarehouseNamespaces(id) : null);
	const tables = $derived(open && kind === 'namespace' ? namespaceTables(id) : null);
	const kids = $derived(children?.current);
	const leaves = $derived(tables?.current);
</script>

<Sidebar.MenuSubItem>
	<div class="flex min-w-0 items-center">
		<button
			type="button"
			class="text-sidebar-foreground/70 hover:bg-sidebar-accent hover:text-sidebar-accent-foreground focus-visible:ring-sidebar-ring flex size-6 shrink-0 items-center justify-center rounded-md outline-hidden focus-visible:ring-2"
			aria-expanded={open}
			aria-label="{open ? 'Close' : 'Open'} {kind} {name}"
			onclick={() => (chosen = !open)}
		>
			<ChevronRight class={['size-3.5 transition-transform', { 'rotate-90': open }]} />
		</button>
		<Sidebar.MenuSubButton isActive={current === id} class="flex-1">
			{#snippet child({ props })}
				<Link {...props} {href} onclick={picked} title={name}>
					<span class="font-mono">{name}</span>
				</Link>
			{/snippet}
		</Sidebar.MenuSubButton>
	</div>
	{#if open}
		<Sidebar.MenuSub class="ms-2.5 me-0 ps-1.5 pe-0">
			{#if kids === undefined || (tables !== null && leaves === undefined)}
				<li class="text-sidebar-foreground/70 px-2 py-1 text-xs">Loading…</li>
			{:else}
				{#if !kids.ok}
					<li class="text-sidebar-foreground/70 px-2 py-1 text-xs">
						Its namespaces could not be listed: {failedRead(kids)}.
					</li>
				{:else}
					{#each kids.data.namespaces as child (child)}
						<Self {project} kind="namespace" id={child} {current} />
					{/each}
				{/if}
				{#if leaves !== undefined && !leaves.ok}
					<li class="text-sidebar-foreground/70 px-2 py-1 text-xs">
						Its tables could not be listed: {failedRead(leaves)}.
					</li>
				{:else if leaves?.ok}
					{#each leaves.data.tables as table (table)}
						{@const tableId = childId(id, table)}
						<Sidebar.MenuSubItem>
							<Sidebar.MenuSubButton isActive={current === tableId} class="ps-6">
								{#snippet child({ props })}
									<Link
										{...props}
										href={tableHref(project, tableId)}
										onclick={picked}
										title={table}
									>
										<Database />
										<span class="font-mono">{table}</span>
									</Link>
								{/snippet}
							</Sidebar.MenuSubButton>
						</Sidebar.MenuSubItem>
					{/each}
				{/if}
				{#if kids.ok && kids.data.namespaces.length === 0 && (leaves === undefined || (leaves.ok && leaves.data.tables.length === 0))}
					<li class="text-sidebar-foreground/70 px-2 py-1 text-xs">Empty.</li>
				{/if}
			{/if}
		</Sidebar.MenuSub>
	{/if}
</Sidebar.MenuSubItem>
