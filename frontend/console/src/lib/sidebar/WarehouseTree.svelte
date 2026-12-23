<script lang="ts">
	// A project's warehouses with their namespaces and tables, as a tree of links, or the estate's own warehouse that the
	// page lies in. A level is read when it is opened. The levels above the current page open by themselves, and so does a
	// lone warehouse.
	import { Database, Folder, FolderOpen, RotateCw, Warehouse } from '@lucide/svelte';
	import { Spinner } from '@ui-kit/core/spinner';
	import { FileTree, type FileTreeNode } from '@ui-kit/core/file-tree';
	import { useSidebar } from '@ui-kit/core/sidebar';
	import { page } from '$app/state';
	import { childId, leafSegment, warehouseOf } from '#lib/api/identifiers.ts';
	import { fetchWarehouseNamespaces } from '#lib/data/remote/warehouses.api.ts';
	import { fetchProject, namespaceTables } from '#lib/remote/warehouses.api.ts';
	import ReadFailed from '#lib/ReadFailed.svelte';
	import { objectHref, type Scope } from '#lib/scope.ts';
	import {
		ancestorNodes,
		failedRead,
		idOf,
		isNamespace,
		nodeOf,
		rowOf,
		type TreeKind,
	} from './tree.ts';
	import NothingHere from '#lib/NothingHere.svelte';

	let {
		scope,
		chosen = $bindable(),
	}: {
		scope: Scope;
		/** By row, what the reader opened or closed. It wins over the levels that open by themselves. */
		chosen: Record<string, boolean>;
	} = $props();

	const read = $derived(scope === null ? null : fetchProject(scope));
	const answer = $derived(read?.current);

	/** The row of the current page. */
	const current = $derived(rowOf(page.params));

	const warehouses = $derived(
		scope !== null
			? answer?.ok
				? answer.data.warehouses.map((w) => w.id)
				: []
			: current === null
				? []
				: [warehouseOf(idOf(current))],
	);

	const openByThemselves = $derived([
		...ancestorNodes(current),
		...(warehouses.length === 1 ? warehouses.map((id) => nodeOf('warehouse', id)) : []),
	]);
	const expandedIds = $derived({
		...Object.fromEntries(openByThemselves.map((id) => [id, true])),
		...chosen,
	});

	function expandedChange(next: Record<string, boolean>): void {
		const changed = Object.entries(next).filter(
			([id, open]) => (expandedIds[id] ?? false) !== open,
		);
		chosen = { ...chosen, ...Object.fromEntries(changed) };
	}

	type Level = {
		open: boolean;
		namespaces: ReturnType<typeof fetchWarehouseNamespaces>;
		tables: ReturnType<typeof namespaceTables> | null;
	};

	function readLevel(node: string): Level {
		const id = idOf(node);
		return {
			open: true,
			namespaces: fetchWarehouseNamespaces(id),
			tables: isNamespace(node) ? namespaceTables(id) : null,
		};
	}

	/** Whether the tree draws a row: it is in one of these warehouses, and every level above it is open. */
	const drawn = (node: string): boolean =>
		warehouses.includes(warehouseOf(idOf(node))) &&
		ancestorNodes(node).every((above) => expandedIds[above]);

	/** `levels` as it last was. A level is read when it opens, and not again because another row changed. */
	let before = new Map<string, Level>();
	// The reads and their answers are in separate deriveds, because a derived does not track the state of a read that it
	// created itself.
	const levels = $derived.by(() => {
		const next = new Map<string, Level>();
		for (const [node, open] of Object.entries(expandedIds)) {
			if (!drawn(node)) continue;
			const known = before.get(node);
			// A closed level keeps its rows, which slide out of view.
			if (known !== undefined && (known.open || !open)) next.set(node, { ...known, open });
			else if (open) next.set(node, readLevel(node));
		}
		before = next;
		return next;
	});

	/** The start of the id of the row that reads a level again; the level's own id follows. */
	const AGAIN = 'again:';
	type Row = FileTreeNode<TreeKind | 'again'>;

	/** Whether another try can answer: a level that is not the reader's to see stays so. */
	const passing = ({ status }: { status: number }): boolean => status !== 403 && status !== 404;

	function readAgain(node: string): void {
		const level = levels.get(node);
		void level?.namespaces.refresh().catch(() => undefined);
		void level?.tables?.refresh().catch(() => undefined);
	}

	function tableNode(id: string): Row {
		return {
			id: nodeOf('table', id),
			name: leafSegment(id),
			href: objectHref(scope, 'table', id),
			data: 'table',
		};
	}

	function folderNode(kind: 'warehouse' | 'namespace', id: string): Row {
		const node = nodeOf(kind, id);
		const base: Row = {
			id: node,
			name: leafSegment(id),
			href: objectHref(scope, kind, id),
			folder: true,
			data: kind,
		};
		const level = levels.get(node);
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
		const again = (!kids.ok && passing(kids)) || (leaves?.ok === false && passing(leaves));
		const listed: Row[] = [
			...(kids.ok ? kids.data.namespaces.map((ns) => folderNode('namespace', ns)) : []),
			...(leaves?.ok ? leaves.data.tables.map((t) => tableNode(childId(id, t))) : []),
		];
		const children: Row[] = again
			? [
					...listed,
					{
						id: `${AGAIN}${node}`,
						name: `Not ${listed.length > 0 ? 'all ' : ''}listed. Try again`,
						data: 'again',
					},
				]
			: listed;
		const message =
			notes.length > 0 ? notes.join(' ') : children.length === 0 ? 'Empty.' : undefined;
		return { ...base, children, ...(message === undefined ? {} : { message }) };
	}

	const tree = $derived(warehouses.map((id) => folderNode('warehouse', id)));

	const sidebar = useSidebar();
	function picked(id: string): void {
		if (id.startsWith(AGAIN)) readAgain(id.slice(AGAIN.length));
		else if (sidebar.isMobile) sidebar.setOpenMobile(false);
	}

	/** The row last brought into view. */
	let shown: string | null = null;
	/** Brings the row of the current page into view, once per page. It runs again as levels are read, because the row
	 *  may be in one of them. */
	function showCurrent(node: HTMLElement): void {
		void tree;
		if (current === shown) return;
		const row = node.querySelector('[aria-current="page"]');
		if (current !== null && row === null) return;
		shown = current;
		const show = () => row?.scrollIntoView({ block: 'nearest' });
		show();
		// A level that is opening still grows, which moves the rows below its first.
		void Promise.allSettled(node.getAnimations({ subtree: true }).map((a) => a.finished)).then(
			show,
		);
	}
</script>

{#snippet kindIcon(node: Row, state: { folder: boolean; expanded: boolean })}
	{#if node.data === 'warehouse'}
		<Warehouse />
	{:else if node.data === 'again'}
		<RotateCw />
	{:else if node.data === 'table'}
		<Database />
	{:else if state.expanded}
		<FolderOpen />
	{:else}
		<Folder />
	{/if}
{/snippet}

<div {@attach showCurrent}>
	{#if scope !== null && answer === undefined}
		<Spinner class="px-2 py-1" size="sm" label="Loading warehouses…" showLabel />
	{:else if answer?.ok === false}
		<ReadFailed what="The warehouses" failure={answer} onretry={() => void read?.refresh()} />
	{:else if tree.length === 0}
		<NothingHere class="px-2 py-1">No warehouse that you can see in this project.</NothingHere>
	{:else}
		<FileTree
			{tree}
			label="Warehouses of {scope ?? 'the estate'}"
			{expandedIds}
			onExpandedIdsChange={expandedChange}
			defaultExpanded={false}
			selected={current}
			onSelectedChange={picked}
			icon={kindIcon}
			indent={12}
			class="font-sans [&_[data-slot=file-tree-message]]:whitespace-normal"
		/>
	{/if}
</div>
