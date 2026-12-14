<script lang="ts" module>
	// The authorization graph around one object, read one hop at a time: the object's own grants and its
	// container edge first (`access/graph`), then, as the reader asks, the container's (namespace,
	// warehouse, project), and a role's assignees (the project's role door). Subjects on the left, the
	// objects they hold rungs on to the right, so the path that grants a rung reads left to right.
	import * as Alert from '@riksarkivet/ui/alert';
	import { Spinner } from '@riksarkivet/ui/spinner';
	import AccessNode, { type AccessNodeType } from '#lib/data/AccessNode.svelte';
	import type { NodeTypes } from '@xyflow/svelte';

	// svelte-flow rule 5: register node components ONCE at module scope, not inline.
	const nodeTypes: NodeTypes = { access: AccessNode };
</script>

<script lang="ts">
	import { Button } from '@riksarkivet/ui/button';
	import type { Edge } from '@xyflow/svelte';
	import { GraphCanvas, layout } from '#lib/flow/index.ts';
	import { levelName, refusalReason, type Level } from '#lib/access/levels.ts';
	import { fetchProjectRole, fetchProjectRoles, roleIdOf } from '#lib/remote/people.api.ts';
	import { fetchAccessGraph } from './remote/access-objects.api';

	let {
		levels,
		project,
		subject = null,
	}: {
		/** The object first, then each container above it, nearest first. */
		levels: readonly Level[];
		/** The project whose roles the graph names and opens; `null` when there is none to read. */
		project: string | null;
		/** The subject the reader asked about, marked on the canvas. */
		subject?: string | null;
	} = $props();

	const focus = $derived(levels[0]);
	const focusKey = $derived(focus ? `${focus.kind}:${focus.id}` : '');

	// How many levels are drawn, and which roles are opened: both held for the object they were opened
	// on, so another object starts from its own hop.
	let opened = $state<{ for: string; depth: number; roles: string[] } | null>(null);
	const depth = $derived(opened?.for === focusKey ? opened.depth : 1);
	const openRoles = $derived(opened?.for === focusKey ? opened.roles : []);

	const graphReads = $derived(
		levels.slice(0, depth).map((level) => ({ level, read: fetchAccessGraph(level) })),
	);
	const roleNamesRead = $derived(project === null ? null : fetchProjectRoles(project));
	const roleReads = $derived(
		project === null
			? []
			: openRoles.map((role) => ({ role, read: fetchProjectRole({ project, role }) })),
	);
	const roleNames = $derived.by(() => {
		const answer = roleNamesRead?.current;
		return new Map(answer?.ok ? answer.data.map((r) => [r.id, r.name]) : []);
	});

	type Drawn = {
		types: Record<string, string>;
		labels: Record<string, string>;
		depths: Record<string, number>;
		edges: { source: string; target: string; relation: string }[];
		/** The node that stands for the next level, once the last drawn level names its container. */
		next: string | null;
		failures: string[];
		loading: boolean;
	};

	const drawn = $derived.by((): Drawn => {
		const types: Record<string, string> = {};
		const labels: Record<string, string> = {};
		const depths: Record<string, number> = {};
		const edges: Drawn['edges'] = [];
		const failures: string[] = [];
		let next: string | null = null;
		let loading = false;
		const add = (id: string, type: string, label: string): void => {
			types[id] ??= type;
			labels[id] ??= label;
		};
		graphReads.forEach(({ level, read }, i) => {
			const answer = read.current;
			if (answer === undefined) {
				loading = true;
				return;
			}
			if (!answer.ok) {
				failures.push(
					`The grants around ${level.kind} ${levelName(level)}: ${refusalReason(answer.status, answer.detail)}.`,
				);
				return;
			}
			const g = answer.data;
			labels[g.object] = levelName(level);
			depths[g.object] = 2 + i;
			for (const n of g.nodes) {
				const role = roleIdOf(n.id);
				add(n.id, n.type, role === null ? n.label : `role ${roleNames.get(role) ?? role}`);
			}
			for (const e of g.edges) {
				edges.push(e);
				const above = levels[i + 1];
				if (e.source === g.object && above !== undefined) {
					// The container is the next level up: name it by its path, not its stored id.
					labels[e.target] = levelName(above);
					depths[e.target] = 3 + i;
					if (i === depth - 1) next = e.target;
				}
			}
		});
		for (const { role, read } of roleReads) {
			const answer = read.current;
			const id = `role:${role}#assignee`;
			if (answer === undefined) {
				loading = true;
				continue;
			}
			if (!answer.ok) {
				failures.push(
					`Who holds role ${roleNames.get(role) ?? role}: ${refusalReason(answer.status, answer.detail)}.`,
				);
				continue;
			}
			for (const assignee of answer.data.assignees ?? []) {
				const nested = roleIdOf(assignee);
				add(
					assignee,
					nested === null ? 'user' : 'role',
					nested === null
						? assignee.replace(/^user:/, '')
						: `role ${roleNames.get(nested) ?? nested}`,
				);
				edges.push({ source: assignee, target: id, relation: 'assignee' });
			}
		}
		return { types, labels, depths, edges, next, failures, loading };
	});

	/** A subject's column: a person first, then a role or other userset, then the objects in order. */
	const columnOf = (id: string): number =>
		drawn.depths[id] ?? (id.includes('#') ? 1 : drawn.types[id] === 'user' ? 0 : 1);

	// Writable deriveds: Svelte Flow writes a drag back through the binding, and the next answer
	// replaces it.
	let nodes = $derived.by((): AccessNodeType[] => {
		const ids = Object.keys(drawn.types);
		const placed = layout(ids, drawn.edges, columnOf, { column: 260 });
		return ids.map((id) => ({
			id,
			type: 'access',
			position: placed.get(id) ?? { x: 0, y: 0 },
			data: {
				fgaId: id,
				fgaType: drawn.types[id] ?? 'unknown',
				label: drawn.labels[id] ?? id,
				focus: drawn.depths[id] === 2,
				selected: id === subject,
			},
		}));
	});
	let edges = $derived<Edge[]>(
		drawn.edges.map((e) => ({
			id: `${e.source}|${e.relation}|${e.target}`,
			source: e.source,
			target: e.target,
			label: e.relation,
			animated: e.relation !== 'parent' && e.relation !== 'project',
		})),
	);
	const fitTrigger = $derived(`${focusKey}:${nodes.length}:${edges.length}`);

	const nextLevel = $derived(drawn.next === null ? undefined : levels[depth]);
	/** The roles on the canvas that are not opened yet. */
	const closedRoles = $derived(
		project === null
			? []
			: Object.keys(drawn.types)
					.map((id) => roleIdOf(id))
					.filter((role): role is string => role !== null && !openRoles.includes(role)),
	);

	function deeper(): void {
		opened = { for: focusKey, depth: depth + 1, roles: openRoles };
	}
	function openRole(role: string): void {
		opened = { for: focusKey, depth, roles: [...openRoles, role] };
	}
	function selectNode(e: { node: { id: string } }): void {
		if (e.node.id === drawn.next) deeper();
		const role = roleIdOf(e.node.id);
		if (role !== null && closedRoles.includes(role)) openRole(role);
	}
</script>

<div class="flex flex-col gap-2" data-testid="access-graph">
	{#each drawn.failures as failure (failure)}
		<Alert.Root variant="info" size="sm"><Alert.Title>{failure}</Alert.Title></Alert.Root>
	{/each}
	{#if nodes.length > 0}
		<div class="border-border h-85 overflow-hidden rounded-sm border">
			<GraphCanvas bind:nodes bind:edges {nodeTypes} {fitTrigger} onnodeclick={selectNode} />
		</div>
	{:else if drawn.loading}
		<Spinner label="Reading the grants around this {focus?.kind}…" showLabel />
	{/if}
	{#if nextLevel !== undefined || closedRoles.length > 0}
		<div class="flex flex-wrap items-center gap-1.5">
			{#if nextLevel !== undefined}
				<Button variant="outline" size="sm" onclick={deeper}>
					Show the grants on {nextLevel.kind}
					{levelName(nextLevel)}
				</Button>
			{/if}
			{#each closedRoles as role (role)}
				<Button variant="outline" size="sm" onclick={() => openRole(role)}>
					Show who holds role {roleNames.get(role) ?? role}
				</Button>
			{/each}
		</div>
	{/if}
</div>
