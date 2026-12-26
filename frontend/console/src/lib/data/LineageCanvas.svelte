<script lang="ts" module>
	import type { EdgeTypes, NodeTypes } from '@xyflow/svelte';
	import LineageEdge, { type LineageEdgeType } from './LineageEdge.svelte';
	import LineageNode, { CHIP_HEIGHT, type LineageNodeType } from './LineageNode.svelte';

	// At module scope, because Svelte Flow needs the same objects on every render.
	const nodeTypes: NodeTypes = { lineage: LineageNode };
	const edgeTypes: EdgeTypes = { lineage: LineageEdge };

	/** Below this zoom the names on the chips are too small to read, so a larger graph is moved around instead. */
	const READABLE = 0.8;
	/** Pixels. */
	const LABEL_HEIGHT = 24;
	const BESIDE_LABEL = { across: 16, down: 26 };
	/** The same as in `FlowAutoFit`. */
	const GUTTER = 16;
	const ABOVE_AND_BELOW = 24;
	const LOWEST_BOX = 112;
	const HIGHEST_BOX = 960;
	/** More chips than this fit the highest box in neither direction, and placing hundreds takes a second or more. */
	const MOST_TURNED = 60;
</script>

<script lang="ts">
	// Draws a table's lineage, data flowing left to right, or from the top down where that is too wide to read. The caller
	// chooses how much of it.
	import { MarkerType } from '@xyflow/svelte';
	import { page } from '$app/state';
	import { leafSegment, parentNamespace } from '#lib/api/identifiers.ts';
	import { catalogPath } from '#lib/catalog-trail.ts';
	import { arrange, GraphCanvas, type Sized } from '#lib/flow/index.ts';
	import { shortMoment } from '#lib/moment.ts';
	import { principalLabel } from '#lib/remote/principal-names.svelte.ts';
	import { scopeOf, type tableHref } from '#lib/scope.ts';
	import type { LineageArrow, LineageDrawing, LineageJob, LineageTable } from './lineage.ts';
	import { versionName, versionSearch } from './provenance.ts';

	let {
		drawing,
		own,
		hrefOf,
	}: { drawing: LineageDrawing; own: LineageTable; hrefOf: typeof tableHref } = $props();

	const scope = $derived(scopeOf(page.params));

	/** Says the namespace only where it is not the page's own table's. */
	function noteOf({ name, standing }: LineageTable): string | null {
		const holder = parentNamespace(name);
		const where = holder === parentNamespace(own.name) ? [] : [`in ${leafSegment(holder)}`];
		if (standing) return where[0] ?? null;
		return [...where, 'that is gone'].join(' ');
	}

	/** One width for all of some chips: the icon and the padding, and room for the longest line of text. */
	const chipWidth = (lines: { name: string; above: string }[]): number =>
		Math.min(
			220,
			Math.max(
				110,
				...lines.map(({ name, above }) =>
					Math.ceil(48 + Math.max(name.length * 8.2, above.length * 7)),
				),
			),
		);
	const tableWidth = $derived(
		chipWidth(
			drawing.tables.map((table) => ({
				name: leafSegment(table.name),
				above: `Table ${noteOf(table) ?? ''}`,
			})),
		),
	);
	const jobWidth = $derived(
		chipWidth(
			drawing.jobs.map(({ job }) => ({
				name: job ?? 'By a service account',
				above: job === null ? 'Job not named' : 'Job',
			})),
		),
	);

	const labelOf = ({ says }: LineageArrow): string => {
		if (says === null) return '';
		if (says === 'clone') return 'clone';
		if (says === 'apart') return 'via a table not shown';
		return versionName(says.commit.version, says.commit.ref);
	};

	/** Where everything goes, and the size of it. */
	function place(down: boolean) {
		const chips = [
			...drawing.tables.map(({ uuid }) => ({ id: uuid, width: tableWidth, height: CHIP_HEIGHT })),
			...drawing.jobs.map(({ id }) => ({ id, width: jobWidth, height: CHIP_HEIGHT })),
		];
		const { nodes: at, routes } = arrange(
			chips,
			drawing.arrows.map((arrow) => {
				const { length } = labelOf(arrow);
				const label = length === 0 ? 0 : LABEL_HEIGHT;
				return { ...arrow, label: { width: length && length * 6.5 + 14, height: label } };
			}),
			{ besideLabel: down ? BESIDE_LABEL.down : BESIDE_LABEL.across, down },
		);
		const corners = chips.map(({ id, width, height }) => {
			const { x, y } = at.get(id) ?? { x: 0, y: 0 };
			return { left: x, right: x + width, top: y, bottom: y + height };
		});
		const lines = [...routes.values()].flatMap(({ points }) => points);
		const left = Math.min(...corners.map((c) => c.left));
		const right = Math.max(...corners.map((c) => c.right));
		const top = Math.min(...corners.map((c) => c.top));
		const bottom = Math.max(...corners.map((c) => c.bottom));
		// The drawing is centred by its chips, so what its lines go beyond them on one side is kept free on both.
		const beyond = Math.max(
			0,
			...lines.map(({ x, y }) =>
				down ? Math.max(left - x, x - right) : Math.max(top - y, y - bottom),
			),
		);
		return {
			at,
			routes,
			down,
			width: right - left + (down ? 2 * beyond : 0),
			height: bottom - top + (down ? 0 : 2 * beyond),
		};
	}

	let boxWidth = $state(0);
	/** The zoom at which some drawing is wholly on view. */
	const zoomFor = ({ width, height }: { width: number; height: number }): number =>
		Math.min(1, (boxWidth - 2 * GUTTER) / width, (HIGHEST_BOX - 2 * ABOVE_AND_BELOW) / height);
	const across = $derived(place(false));
	const placed = $derived.by(() => {
		const { size: chips } = across.at;
		if (boxWidth === 0 || chips > MOST_TURNED || zoomFor(across) >= READABLE) return across;
		const downwards = place(true);
		return zoomFor(downwards) > zoomFor(across) ? downwards : across;
	});
	const fits = $derived(boxWidth > 0 && zoomFor(placed) >= READABLE);
	const boxHeight = $derived.by(() => {
		const byWidth = Math.min(1, Math.max(READABLE, (boxWidth - 2 * GUTTER) / placed.width));
		const wanted = placed.height * (boxWidth === 0 ? 1 : byWidth) + 2 * ABOVE_AND_BELOW;
		return Math.round(Math.min(HIGHEST_BOX, Math.max(LOWEST_BOX, wanted)));
	});

	const jobData = ({ job, namespace, author }: LineageJob): LineageNodeType['data'] => {
		const who = author === null ? null : principalLabel(author);
		return {
			kind: 'job',
			name: job ?? (who ? `By ${who.text}` : 'By nobody recorded'),
			note: job === null ? 'not named' : null,
			title: job === null ? (who?.title ?? '') : namespace ? `${namespace} / ${job}` : job,
			width: jobWidth,
			own: false,
			dashed: job === null,
			href: null,
		};
	};
	const tableData = (table: LineageTable): LineageNodeType['data'] => ({
		kind: 'table',
		name: leafSegment(table.name),
		note: noteOf(table),
		title: catalogPath(table.name),
		width: tableWidth,
		own: table.uuid === own.uuid,
		dashed: !table.standing,
		href:
			table.uuid === own.uuid || !table.standing ? null : hrefOf(scope, table.name, 'tab=lineage'),
	});

	// Svelte Flow writes back through the bindings, and the next drawing replaces what it wrote.
	let nodes = $derived<Sized<LineageNodeType>[]>(
		[
			...drawing.tables.map((table) => ({ id: table.uuid, data: tableData(table) })),
			...drawing.jobs.map((job) => ({ id: job.id, data: jobData(job) })),
		].map((node) => ({
			...node,
			type: 'lineage' as const,
			position: placed.at.get(node.id) ?? { x: 0, y: 0 },
			measured: { width: node.data.width, height: CHIP_HEIGHT },
		})),
	);

	const names = $derived(new Map(nodes.map(({ id, data }) => [id, data.name])));
	/** An arrow as it is read out: `load-orders to orders: v9`. */
	function spoken(arrow: LineageArrow): string {
		const ends = [arrow.source, arrow.target].map((id) => names.get(id) ?? '').join(' to ');
		const label = labelOf(arrow);
		return label === '' ? ends : `${ends}: ${label}`;
	}

	const LINE = 'var(--muted-foreground)';
	function edgeData(arrow: LineageArrow): LineageEdgeType['data'] {
		const { points, label } = placed.routes.get(arrow.id) ?? { points: [], label: { x: 0, y: 0 } };
		const drawnAt = { label: labelOf(arrow), points, down: placed.down, labelAt: label };
		if (arrow.says === null || typeof arrow.says === 'string')
			return { ...drawnAt, title: null, opens: null, href: null };
		const { commit, table } = arrow.says;
		const who = commit.author ? ` by ${principalLabel(commit.author).text}` : '';
		return {
			...drawnAt,
			title: `Written ${shortMoment(commit.committed_at)}${who}`,
			opens: `${drawnAt.label} of ${leafSegment(table.name)}`,
			href: table.standing
				? hrefOf(scope, table.name, versionSearch(commit.version, commit.ref))
				: null,
		};
	}
	let edges = $derived<LineageEdgeType[]>(
		drawing.arrows.map((arrow) => ({
			id: arrow.id,
			source: arrow.source,
			target: arrow.target,
			type: 'lineage' as const,
			ariaLabel: spoken(arrow),
			data: edgeData(arrow),
			markerEnd: { type: MarkerType.ArrowClosed, width: 16, height: 16, color: LINE },
			style: `stroke: ${LINE}; stroke-width: 1.5;${arrow.says === 'apart' ? ' stroke-dasharray: 6 4;' : ''}`,
		})),
	);
</script>

<div
	class="overflow-hidden rounded-lg border"
	style:height="{boxHeight}px"
	bind:clientWidth={boxWidth}
	data-testid="lineage-graph"
>
	<!-- The wheel scrolls the page, and a graph that is wholly on view stays where it is. -->
	<GraphCanvas
		bind:nodes
		bind:edges
		{nodeTypes}
		{edgeTypes}
		fitTrigger="{placed.down} {nodes.map(({ id }) => id).join()}"
		fitAround={own.uuid}
		fitFloor={READABLE}
		minZoom={0.1}
		controls={!fits}
		panOnDrag={!fits}
		zoomOnScroll={false}
		zoomOnDoubleClick={false}
		preventScrolling={false}
		nodesDraggable={false}
		nodesConnectable={false}
	/>
</div>
