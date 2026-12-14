<script lang="ts" module>
	import type { HierarchyLevel } from './hierarchy-node.svelte';

	/** Mirrors the pages' status-aware `ApiResult` (`#lib/api/client.ts`): 0 = fetch-level
	 *  failure/offline. Declared structurally, so the view owns no API client and a page hands its
	 *  catalog reads straight in. */
	export type HierarchyResult<T> =
		| { ok: true; data: T }
		| { ok: false; status: number; detail: string };

	/** The project→warehouse rung, as both pages' catalog reads already spell it. Structural: a
	 *  richer record (with `status`, `protected`, …) passes without an adapter. */
	export type HierarchyWarehouse = { id: string; bucket: string };

	/** The warehouse→namespace rung: the namespaces directly under a warehouse, as ids
	 *  (`<warehouse>$<name>`), from the spec's ListNamespaces on the warehouse's own name. */
	export type FetchHierarchyNamespaces = (
		warehouseId: string,
	) => Promise<HierarchyResult<{ namespaces: string[] }>>;

	/** The namespace→table rung. The catalog's `GET /v1/namespace/{id}/table/list` shape. */
	export type FetchHierarchyTables = (
		namespaceId: string,
	) => Promise<HierarchyResult<{ tables: string[] }>>;

	/** One rung, as `hrefFor` receives it. `id` is the OBJECT id and differs from `label` where the
	 *  two diverge — a table's label is its bare name (`features`) while its id is the qualified
	 *  `<namespace>$<table>` the catalog routes on. Passing the label would build a URL to nothing. */
	export type HierarchyRung = { level: HierarchyLevel; id: string; label: string };

	/** Where a rung navigates, or `null` to leave it a plain box.
	 *
	 *  The CALLER builds the URL, on the same reasoning that keeps the two rung reads as props: this
	 *  component is mounted by home's `/projects/<id>` and the lakehouse's Overview, whose route
	 *  namespaces differ, and pages may not import each other. A library that hardcoded
	 *  `/lakehouse/catalog/...` would be asserting one page's routing from inside a shared package. */
	export type HierarchyHref = (rung: HierarchyRung) => string | null;

	export type ProjectHierarchyProps = {
		/** The project at the top of the tree — the root rung's label. */
		project: string;
		/** Its warehouses. An empty list is a real state, not a loading one. */
		warehouses: HierarchyWarehouse[];
		fetchNamespaces: FetchHierarchyNamespaces;
		fetchTables: FetchHierarchyTables;
		/** Tables drawn per namespace before the view says "+k more" (default 8). */
		maxTables?: number;
		/** Makes the graph a MAP rather than a picture. Omit and every rung stays a plain box, which is
		 *  what it was until 2026-08-16: the one view drawing project › warehouse › namespace › table
		 *  could not take you to any of them, and sat beside a separate text drill-down with nothing
		 *  linking the two. */
		hrefFor?: HierarchyHref;
	};
</script>

<script lang="ts">
	import { untrack } from 'svelte';
	// The hierarchy view (#104, the 2026-08-05 ruling): the relationship the estate is BUILT
	// on — project › warehouse › namespace › table — drawn as a graph, immediately, not behind a tab.
	// Mechanism from `#lib/flow` (GraphCanvas, the read-only viewer), framed for reading when it is
	// drawn and whenever its box changes size: the tree fits the box's width, the box grows with the
	// tree up to `MAX_BOX_H`, and a tree taller than that is drawn from its top at a zoom no smaller
	// than `READABLE`, for the reader to pan.
	//
	// TWO pages render it — `/projects/<id>` and the catalog Overview (#109). Transport-agnostic: the
	// two rung reads arrive as async props and each page supplies its own data functions.
	//
	// The canvas needs the two stylesheets `app.css` imports `layer(base)` (the vendor sheet, then
	// `#lib/flow/styles.css`'s token mapping), or it paints in the vendor's light-mode hex.
	//
	// The tree is fetched rung by rung and drawn HONESTLY: each namespace draws at most `maxTables`
	// tables and then says "+k more" as its own node — a capped view that looks complete is how a
	// hierarchy lies. A rung whose read failed renders an "unreadable" node rather than disappearing
	// (a listing you cannot read hides namespaces you cannot see — the estate's own listing rule).
	import type { Edge, Node, NodeTypes } from '@xyflow/svelte';
	import * as Empty from '@riksarkivet/ui/empty';
	import { Spinner } from '@riksarkivet/ui/spinner';
	import { GraphCanvas } from '#lib/flow/index.ts';
	import HierarchyNode, { type HierarchyData } from './hierarchy-node.svelte';
	import { leafSegment } from '#lib/api/identifiers.ts';

	let {
		project,
		warehouses,
		fetchNamespaces,
		fetchTables,
		maxTables = 8,
		hrefFor,
	}: ProjectHierarchyProps = $props();

	// The tree reads LEFT TO RIGHT: one column per rung, each leaf a row of its own. A wide estate then
	// grows downwards, where the page scrolls and the canvas pans, instead of sideways, where the only
	// way to show it whole was to shrink every label past reading.
	/** A rung's column width: a node (`w-44`, 176 px) and the room its edges cross. */
	const COL_W = 220;
	/** A leaf's row height: a node and a gap. */
	const ROW_H = 56;
	/** The tallest node (a warehouse, with its bucket line). */
	const NODE_H = 64;
	/** The content's width at natural size: three columns, then the last rung's nodes. */
	const CONTENT_W = 3 * COL_W + 176;
	/** The gutter the framing keeps on each side (FlowAutoFit's). */
	const GUTTER = 16;
	/** Below this zoom a label stops reading, so the canvas pans rather than shrink further. */
	const READABLE = 0.8;
	/** The tallest the box grows; past it the reader pans. */
	const MAX_BOX_H = 840;

	/** The box's width, as laid out, which sets the zoom the graph is drawn at. */
	let boxWidth = $state(0);

	/** The box follows the content at the zoom its width allows, up to `MAX_BOX_H`. */
	function boxHeight(contentHeight: number): number {
		const zoom = boxWidth > 0 ? Math.min(1, (boxWidth - 2 * GUTTER) / CONTENT_W) : 1;
		return Math.round(Math.min(MAX_BOX_H, Math.max(160, contentHeight * zoom + 2 * GUTTER)));
	}

	// Registered ONCE at module-ish scope (the five rules): keys match node.type exactly.
	const nodeTypes: NodeTypes = { rung: HierarchyNode };

	type Tree = {
		// warehouse id -> namespaces (null = the read failed)
		namespaces: Map<string, string[] | null>;
		// namespace id -> { tables, more } (null = the read failed)
		tables: Map<string, { tables: string[]; more: number } | null>;
	};

	// The refetch key is the SUBJECT, not the props' identity. A caller whose `warehouses` array is
	// re-derived on every render (the lakehouse's is, off a registry query) would otherwise re-walk
	// the whole tree on each pass; keying on the ids means a re-derive that changed nothing refetches
	// nothing.
	const key = $derived(`${project}\u0000${warehouses.map((w) => w.id).join('\u0001')}`);

	// The walk, one per key. `untrack`: `load()` reads `warehouses` and both fetchers in its synchronous
	// prologue, and tracked they would make a caller's re-derived array or inline arrow prop (the
	// project page passes both) re-walk every warehouse and namespace on an identity-only change. The
	// key IS the subject. The template awaits the latest walk only, so an answer to a superseded key, or
	// one landing after the component is gone, is never drawn.
	const walk = $derived.by(() => {
		void key;
		return untrack(() => load());
	});

	async function load(): Promise<Tree> {
		const cap = maxTables;
		const namespaces = new Map<string, string[] | null>();
		await Promise.all(
			warehouses.map(async (w) => {
				const res = await fetchNamespaces(w.id);
				namespaces.set(w.id, res.ok ? res.data.namespaces : null);
			}),
		);
		const allNs = [...new Set([...namespaces.values()].flatMap((n) => n ?? []))];
		const tables = new Map<string, { tables: string[]; more: number } | null>();
		await Promise.all(
			allNs.map(async (ns) => {
				const res = await fetchTables(ns);
				tables.set(
					ns,
					res.ok
						? {
								tables: res.data.tables.slice(0, cap),
								more: Math.max(0, res.data.tables.length - cap),
							}
						: null,
				);
			}),
		);
		return { namespaces, tables };
	}

	/** A tidy left-to-right tree: leaves take sequential rows, every parent centres beside its children. */
	function build(t: Tree): { nodes: Node[]; edges: Edge[]; height: number } {
		const nodes: Node[] = [];
		const edges: Edge[] = [];
		let slot = 0;
		const LEVELS = ['project', 'warehouse', 'namespace', 'table'] as const;
		// `more` and `err` nodes get NO href on purpose — neither names an object you can open, and a
		// link to nowhere is worse than a plain box.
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
		): number => {
			nodes.push({
				id,
				type: 'rung',
				position: { x: level * COL_W, y },
				data: { label, level: LEVELS[level], ...extra } satisfies HierarchyData,
				// A VIEWER: connections and dragging are off, these just silence handles.
				draggable: false,
				connectable: false,
			});
			return y;
		};
		const centre = (ys: number[]): number =>
			ys.length ? (Math.min(...ys) + Math.max(...ys)) / 2 : slot++ * ROW_H;

		const warehouseYs: number[] = [];
		for (const w of warehouses) {
			const wid = `w:${w.id}`;
			const namespaces = t.namespaces.get(w.id);
			const nsYs: number[] = [];
			for (const ns of namespaces ?? []) {
				const nid = `n:${ns}`;
				const entry = t.tables.get(ns);
				const tableYs: number[] = [];
				if (entry === null) {
					tableYs.push(node(`${nid}:err`, 'tables unreadable', 3, slot++ * ROW_H, { err: true }));
					edges.push({ id: `${nid}-err`, source: nid, target: `${nid}:err` });
				} else if (entry) {
					for (const tb of entry.tables) {
						// The table's OBJECT id is qualified (`<ns>$<table>`); its label is the bare name.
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
				// Drawn beside its warehouse, so the label is its own name; the link keeps the whole id.
				nsYs.push(node(nid, leafSegment(ns), 2, centre(tableYs), link('namespace', ns, ns)));
				edges.push({ id: `${wid}-${ns}`, source: wid, target: nid });
			}
			if (namespaces === null) {
				const eid = `${wid}:err`;
				nsYs.push(node(eid, 'namespaces unreadable', 2, slot++ * ROW_H, { err: true }));
				edges.push({ id: `${wid}-err`, source: wid, target: eid });
			}
			warehouseYs.push(
				node(wid, w.id, 1, centre(nsYs), {
					detail: `s3://${w.bucket}`,
					...link('warehouse', w.id, w.id),
				}),
			);
			edges.push({ id: `p-${w.id}`, source: 'p', target: wid });
			// Half a row between warehouses, so two holding one row each keep apart.
			slot += 0.5;
		}
		node('p', project, 0, centre(warehouseYs), link('project', project, project));
		const bottom = Math.max(...nodes.map((n) => n.position.y));
		return { nodes, edges, height: bottom + NODE_H };
	}
</script>

{#if warehouses.length === 0}
	<Empty.Root size="sm" align="start" class="py-1">
		<Empty.Title>
			No warehouses yet — the hierarchy starts when the first one is created.
		</Empty.Title>
	</Empty.Root>
{:else}
	{#await walk}
		<Spinner label="Loading the hierarchy…" showLabel />
	{:then tree}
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
			/>
		</div>
	{/await}
{/if}
