<script lang="ts" module>
	import type { HierarchyLevel } from './hierarchy-node.svelte';

	/** The same shape as `ApiResult` in `#lib/api/client.ts`. */
	export type HierarchyResult<T> =
		| { ok: true; data: T }
		| { ok: false; status: number; detail: string };

	export type HierarchyWarehouse = { id: string; bucket: string };

	/** A read as the data layer holds it: `current` is its last answer, which a later one replaces. */
	type HierarchyRead<T> = { readonly current: HierarchyResult<T> | undefined };

	/** Reads the namespaces directly under a warehouse, as ids (`<warehouse>$<name>`). */
	export type FetchHierarchyNamespaces = (
		warehouseId: string,
	) => HierarchyRead<{ namespaces: string[] }>;

	/** Reads the tables of a namespace, as bare names. */
	export type FetchHierarchyTables = (namespaceId: string) => HierarchyRead<{ tables: string[] }>;

	/** Build a link from `id`: a table's `label` is only its bare name. */
	export type HierarchyRung = { level: HierarchyLevel; id: string; label: string };

	/** The page of an object, or `null` for no link. */
	export type HierarchyHref = (rung: HierarchyRung) => string | null;

	export type ProjectHierarchyProps = {
		project: string;
		warehouses: HierarchyWarehouse[];
		fetchNamespaces: FetchHierarchyNamespaces;
		fetchTables: FetchHierarchyTables;
		/** How many tables to draw for a namespace; the rest are counted. */
		maxTables?: number;
		hrefFor?: HierarchyHref;
	};
</script>

<script lang="ts">
	// A project's warehouses, namespaces and tables as a tree, left to right. A listing that could not be read is drawn as
	// a node of its own.
	import type { Edge, Node, NodeTypes } from '@xyflow/svelte';
	import { Spinner } from '@ui-kit/core/spinner';
	import { GraphCanvas } from '#lib/flow/index.ts';
	import HierarchyNode, { type HierarchyData } from './hierarchy-node.svelte';
	import { leafSegment } from '#lib/api/identifiers.ts';
	import NothingHere from '#lib/NothingHere.svelte';

	let {
		project,
		warehouses,
		fetchNamespaces,
		fetchTables,
		maxTables = 8,
		hrefFor,
	}: ProjectHierarchyProps = $props();

	/** `w-52` in `hierarchy-node.svelte`. */
	const NODE_W = 208;
	/** The rest is room for the edges. */
	const COL_W = 252;
	const ROW_H = 64;
	/** The height of a warehouse, the tallest node. */
	const NODE_H = 68;
	const CONTENT_W = 3 * COL_W + NODE_W;
	/** The same as in `FlowAutoFit`. */
	const GUTTER = 16;
	/** The smallest zoom at which a label can be read. */
	const READABLE = 0.8;
	const MAX_BOX_H = 960;

	let boxWidth = $state(0);

	/** The tree's height at the zoom that `boxWidth` allows, up to `MAX_BOX_H`. */
	function boxHeight(contentHeight: number): number {
		const zoom = boxWidth > 0 ? Math.min(1, (boxWidth - 2 * GUTTER) / CONTENT_W) : 1;
		return Math.round(Math.min(MAX_BOX_H, Math.max(160, contentHeight * zoom + 2 * GUTTER)));
	}

	const nodeTypes: NodeTypes = { rung: HierarchyNode };

	/** By the parent's id; null where the read failed. */
	type Tree = {
		namespaces: Map<string, string[] | null>;
		tables: Map<string, { tables: string[]; more: number } | null>;
	};

	const key = $derived(`${project}\u0000${warehouses.map((w) => w.id).join('\u0001')}`);

	/** What each read answered, by its parent's id and null where it failed; null in all while one is out. */
	function answers<T, Shown>(
		reads: readonly { id: string; read: HierarchyRead<T> }[],
		shown: (data: T) => Shown,
	): Map<string, Shown | null> | null {
		const found = new Map<string, Shown | null>();
		for (const { id, read } of reads) {
			if (read.current === undefined) return null;
			found.set(id, read.current.ok ? shown(read.current.data) : null);
		}
		return found;
	}

	const namespaceReads = $derived(warehouses.map(({ id }) => ({ id, read: fetchNamespaces(id) })));
	const namespaces = $derived(answers(namespaceReads, (data) => data.namespaces));
	const tableReads = $derived(
		[...new Set([...(namespaces?.values() ?? [])].flatMap((ids) => ids ?? []))].map((id) => ({
			id,
			read: fetchTables(id),
		})),
	);
	const tables = $derived(
		answers(tableReads, (data) => ({
			tables: data.tables.slice(0, maxTables),
			more: Math.max(0, data.tables.length - maxTables),
		})),
	);
	const tree = $derived<Tree | null>(
		namespaces === null || tables === null ? null : { namespaces, tables },
	);

	/** Each leaf gets a row of its own, and each parent is centred beside its children. A parent stands before its
	 *  children in `nodes`, which is the order that the Tab key and a screen reader follow. */
	function build(t: Tree): { nodes: Node[]; edges: Edge[]; height: number } {
		const nodes: Node[] = [];
		const edges: Edge[] = [];
		let slot = 0;
		const LEVELS = ['project', 'warehouse', 'namespace', 'table'] as const;
		const link = (level: HierarchyLevel, id: string, label: string): Partial<HierarchyData> => {
			const href = hrefFor?.({ level, id, label });
			return href ? { href } : {};
		};
		const node = (
			id: string,
			label: string,
			level: 0 | 1 | 2 | 3,
			y: number,
			extra: Partial<HierarchyData> = {},
			at = nodes.length,
		): number => {
			nodes.splice(at, 0, {
				id,
				type: 'rung',
				position: { x: level * COL_W, y },
				data: { label, level: LEVELS[level], ...extra } satisfies HierarchyData,
				draggable: false,
				connectable: false,
			});
			return y;
		};
		const centre = (ys: number[]): number =>
			ys.length ? (Math.min(...ys) + Math.max(...ys)) / 2 : slot++ * ROW_H;

		const warehouseYs: number[] = [];
		for (const w of warehouses) {
			const warehouseAt = nodes.length;
			const wid = `w:${w.id}`;
			const namespaces = t.namespaces.get(w.id);
			const nsYs: number[] = [];
			for (const ns of namespaces ?? []) {
				const namespaceAt = nodes.length;
				const nid = `n:${ns}`;
				const entry = t.tables.get(ns);
				const tableYs: number[] = [];
				if (entry === null) {
					tableYs.push(node(`${nid}:err`, 'tables unreadable', 3, slot++ * ROW_H, { err: true }));
					edges.push({ id: `${nid}-err`, source: nid, target: `${nid}:err` });
				} else if (entry) {
					for (const tb of entry.tables) {
						tableYs.push(
							node(`t:${ns}$${tb}`, tb, 3, slot++ * ROW_H, link('table', `${ns}$${tb}`, tb)),
						);
						edges.push({ id: `${nid}-${tb}`, source: nid, target: `t:${ns}$${tb}` });
					}
					if (entry.more > 0) {
						tableYs.push(
							node(`${nid}:more`, `+${entry.more} more`, 3, slot++ * ROW_H, { more: true }),
						);
						edges.push({ id: `${nid}-more`, source: nid, target: `${nid}:more` });
					}
				}
				nsYs.push(
					node(nid, leafSegment(ns), 2, centre(tableYs), link('namespace', ns, ns), namespaceAt),
				);
				edges.push({ id: `${wid}-${ns}`, source: wid, target: nid });
			}
			if (namespaces === null) {
				const eid = `${wid}:err`;
				nsYs.push(node(eid, 'namespaces unreadable', 2, slot++ * ROW_H, { err: true }));
				edges.push({ id: `${wid}-err`, source: wid, target: eid });
			}
			warehouseYs.push(
				node(
					wid,
					w.id,
					1,
					centre(nsYs),
					{ detail: `s3://${w.bucket}`, ...link('warehouse', w.id, w.id) },
					warehouseAt,
				),
			);
			edges.push({ id: `p-${w.id}`, source: 'p', target: wid });
			// Half a row between two warehouses, whose nodes are taller than a row.
			slot += 0.5;
		}
		node('p', project, 0, centre(warehouseYs), link('project', project, project), 0);
		const bottom = Math.max(...nodes.map((n) => n.position.y));
		return { nodes, edges, height: bottom + NODE_H };
	}
</script>

{#if warehouses.length === 0}
	<NothingHere>No warehouses yet — the hierarchy starts when the first one is created.</NothingHere>
{:else if tree === null}
	<Spinner label="Loading the hierarchy…" showLabel />
{:else}
	{@const graph = build(tree)}
	<div
		data-slot="project-hierarchy"
		class="w-full min-w-0 overflow-hidden rounded-lg border"
		style:height="{boxHeight(graph.height)}px"
		bind:clientWidth={boxWidth}
	>
		<GraphCanvas
			nodes={graph.nodes}
			edges={graph.edges}
			{nodeTypes}
			fitTrigger={key}
			fitFloor={READABLE}
			minZoom={0.05}
			nodesDraggable={false}
			nodesConnectable={false}
			zoomOnScroll={false}
			preventScrolling={false}
		/>
	</div>
{/if}
