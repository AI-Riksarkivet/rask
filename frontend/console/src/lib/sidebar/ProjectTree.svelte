<script lang="ts">
	// The open project's warehouses, as a tree the reader expands (`@riksarkivet/ui/file-tree`): each
	// warehouse opens into its namespaces, and each namespace into its own namespaces and its tables. Each
	// level is read when it opens, one listing per expand, from the doors the pages already use (the
	// project's record, the spec's ListNamespaces and ListTables), so a closed tree costs one read and a
	// deep project is never walked whole. Every row is a link to its object's page; the page on screen is
	// the selected row, and every level above it opens by itself until the reader closes it.
	import { ChevronRight, Database, Folder, FolderOpen, Warehouse } from '@lucide/svelte';
	import * as Alert from '@riksarkivet/ui/alert';
	import * as Collapsible from '@riksarkivet/ui/collapsible';
	import * as Empty from '@riksarkivet/ui/empty';
	import { Spinner } from '@riksarkivet/ui/spinner';
	import { FileTree, type FileTreeNode } from '@riksarkivet/ui/file-tree';
	import * as Sidebar from '@riksarkivet/ui/sidebar';
	import { useSidebar } from '@riksarkivet/ui/sidebar';
	import { page } from '$app/state';
	import { childId, leafSegment } from '#lib/api/identifiers.ts';
	import { fetchWarehouseNamespaces } from '#lib/data/remote/warehouses.api.ts';
	import { fetchProject, namespaceTables } from '#lib/remote/warehouses.api.ts';
	import { namespaceHref, tableHref, warehouseHref } from '#lib/scope.ts';
	import { ancestorNodes, failedRead, nodeOf, type TreeKind } from './tree.ts';

	let { project, active }: { project: string; active: boolean } = $props();

	const read = $derived(fetchProject(project));
	const answer = $derived(read.current);

	/** The node of the object the page shows: the selected row. */
	const current = $derived(
		page.params['table'] !== undefined
			? nodeOf('table', page.params['table'])
			: page.params['namespace'] !== undefined
				? nodeOf('namespace', page.params['namespace'])
				: page.params['warehouse'] !== undefined
					? nodeOf('warehouse', page.params['warehouse'])
					: null,
	);

	// What the reader opened or closed holds; every level above the page on screen is open otherwise.
	let chosen = $state<Record<string, boolean>>({});
	const expandedIds = $derived({
		...Object.fromEntries(ancestorNodes(current).map((id) => [id, true])),
		...chosen,
	});

	function expandedChange(next: Record<string, boolean>): void {
		const changed = Object.entries(next).filter(
			([id, open]) => (expandedIds[id] ?? false) !== open,
		);
		chosen = { ...chosen, ...Object.fromEntries(changed) };
	}

	// The reads of every level ever opened, made here and read below: a derived that made a read and read
	// its answer would never see the answer land, since state a derived creates is not tracked by it.
	const reads = $derived(
		new Map(
			Object.keys(expandedIds).map((node) => {
				const [kind, id] = [node.slice(0, 1), node.slice(2)];
				return [
					node,
					{
						namespaces: fetchWarehouseNamespaces(id),
						tables: kind === 'n' ? namespaceTables(id) : null,
					},
				];
			}),
		),
	);

	function tableNode(id: string): FileTreeNode<TreeKind> {
		return {
			id: nodeOf('table', id),
			name: leafSegment(id),
			href: tableHref(project, id),
			data: 'table',
		};
	}

	/** A warehouse or namespace: a folder whose children are its listings' answers once both are in. */
	function folderNode(kind: 'warehouse' | 'namespace', id: string): FileTreeNode<TreeKind> {
		const node = nodeOf(kind, id);
		const base: FileTreeNode<TreeKind> = {
			id: node,
			name: leafSegment(id),
			href: kind === 'warehouse' ? warehouseHref(project, id) : namespaceHref(project, id),
			folder: true,
			data: kind,
		};
		const level = reads.get(node);
		const kids = level?.namespaces.current;
		const leaves =
			level === undefined ? undefined : level.tables === null ? null : level.tables.current;
		if (kids === undefined || leaves === undefined) return base;
		const notes = [
			...(kids.ok ? [] : [`Its namespaces could not be listed: ${failedRead(kids)}.`]),
			...(leaves === null || leaves.ok
				? []
				: [`Its tables could not be listed: ${failedRead(leaves)}.`]),
		];
		const children = [
			...(kids.ok ? kids.data.namespaces.map((ns) => folderNode('namespace', ns)) : []),
			...(leaves?.ok ? leaves.data.tables.map((t) => tableNode(childId(id, t))) : []),
		];
		const message =
			notes.length > 0 ? notes.join(' ') : children.length === 0 ? 'Empty.' : undefined;
		return { ...base, children, ...(message === undefined ? {} : { message }) };
	}

	const tree = $derived(
		answer?.ok ? answer.data.warehouses.map((w) => folderNode('warehouse', w.id)) : [],
	);

	const sidebar = useSidebar();
	/** The mobile sheet closes once the reader picks a page in it. */
	function picked(): void {
		if (sidebar.isMobile) sidebar.setOpenMobile(false);
	}

	let groupChosen = $state<boolean | null>(null);
	const open = $derived(groupChosen ?? true);
</script>

{#snippet kindIcon(node: FileTreeNode<TreeKind>, state: { folder: boolean; expanded: boolean })}
	{#if node.data === 'warehouse'}
		<Warehouse />
	{:else if node.data === 'table'}
		<Database />
	{:else if state.expanded}
		<FolderOpen />
	{:else}
		<Folder />
	{/if}
{/snippet}

<!-- The row is the list's item and holds the collapsible, so every child of the sidebar's list is an
     `li`. -->
<Sidebar.MenuItem>
	<Collapsible.Root {open} onOpenChange={(next) => (groupChosen = next)} class="group/tree">
		<Collapsible.Trigger>
			{#snippet child({ props })}
				<Sidebar.MenuButton {...props} tooltipContent="Warehouses" isActive={active}>
					<Warehouse />
					<span>Warehouses</span>
					<ChevronRight
						class="ms-auto transition-transform group-data-[state=open]/tree:rotate-90"
					/>
				</Sidebar.MenuButton>
			{/snippet}
		</Collapsible.Trigger>
		<Collapsible.Content>
			<div class="py-0.5 ps-2 pe-1" data-testid="project-tree">
				{#if answer === undefined}
					<Spinner class="px-2 py-1" size="sm" label="Loading warehouses…" showLabel />
				{:else if !answer.ok}
					<Alert.Root variant="destructive" size="sm" class="text-[0.8125rem]">
						<Alert.Title>The warehouses could not be listed: {failedRead(answer)}.</Alert.Title>
					</Alert.Root>
				{:else if tree.length === 0}
					<Empty.Root size="sm" align="start" class="px-2 py-1">
						<Empty.Title>No warehouse yet.</Empty.Title>
					</Empty.Root>
				{:else}
					<FileTree
						{tree}
						label="Warehouses of {project}"
						{expandedIds}
						onExpandedIdsChange={expandedChange}
						defaultExpanded={false}
						selected={current}
						onSelectedChange={picked}
						icon={kindIcon}
						indent={12}
					/>
				{/if}
			</div>
		</Collapsible.Content>
	</Collapsible.Root>
</Sidebar.MenuItem>
