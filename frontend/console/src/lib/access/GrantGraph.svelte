<script lang="ts">
	// The grants stored around one node. It starts with the node's own, and each node opened adds those around that one, so
	// the store is never read whole.
	import { Filter } from '@lucide/svelte';
	import * as Alert from '@ui-kit/core/alert';
	import { Button } from '@ui-kit/core/button';
	import * as Popover from '@ui-kit/core/popover';
	import { Spinner } from '@ui-kit/core/spinner';
	import { goto } from '$app/navigation';
	import { page } from '$app/state';
	import { parentNamespaceOrNull } from '#lib/api/identifiers.ts';
	import { controlTick, liveRead } from '#lib/live/tick.svelte.ts';
	import {
		fetchAccessModel,
		fetchHop,
		fetchObjectTuples,
		fetchStoredRole,
	} from '#lib/remote/access.api.ts';
	import { principalLabel } from '#lib/remote/principal-names.svelte.ts';
	import AccessCanvas from './AccessCanvas.svelte';
	import { kindWords, objectWords } from './asked-words.ts';
	import FacetRail from './FacetRail.svelte';
	import { applyFacets, grantGraph, idType, type Facets, type GraphNode } from './graph.ts';
	import Inspector from './Inspector.svelte';
	import { levelName, refusalReason } from './levels.ts';
	import { subjectForms } from './model-graph.ts';
	import ObjectField from './ObjectField.svelte';
	import { principalKey, storeSubject } from './principal.ts';
	import { graphHref } from './question.ts';
	import { kindOfHolder, ownName, roleIdInShort } from './way-words.ts';

	const modelRead = fetchAccessModel();
	const model = $derived(modelRead.current);
	const dsl = $derived(model?.ok ? model.data.dsl : null);

	const from = $derived.by(() => {
		const sub = page.data.me?.sub;
		return page.url.searchParams.get('from') ?? (sub === undefined ? '' : storeSubject(sub));
	});
	const fromRead = $derived(from === '' ? null : fetchObjectTuples(from));
	const fromAnswer = $derived(fromRead?.current);
	/** The start as the store holds it: it answers a table or a namespace asked for by its name with its uuid object. */
	const start = $derived.by(() => {
		if (fromAnswer === undefined) return null;
		return (fromAnswer.ok ? fromAnswer.data.tuples[0]?.object : undefined) ?? from;
	});
	/** Every table and namespace has at least the tuple that names its container. */
	const absent = $derived(
		fromAnswer?.ok === true &&
			fromAnswer.data.tuples.length === 0 &&
			(from.startsWith('table:') || from.startsWith('namespace:')),
	);

	/** The nodes opened beyond the start, which count only for the start they were opened from. */
	let added = $state.raw<{ start: string | null; nodes: readonly string[] }>({
		start: null,
		nodes: [],
	});
	const opened = $derived(
		start === null || absent ? [] : [start, ...(added.start === start ? added.nodes : [])],
	);
	const hops = $derived(
		dsl === null
			? []
			: opened.map((node) => fetchHop({ node, forms: subjectForms(dsl, idType(node)) })),
	);
	const answers = $derived(hops.map((hop) => hop.current));
	const failure = $derived(answers.find((a) => a?.ok === false));
	const tuples = $derived(answers.flatMap((a) => (a?.ok ? a.data.tuples : [])));
	const partial = $derived(answers.some((a) => a?.ok === true && a.data.truncated));

	const whole = $derived(start === null || !answers[0]?.ok ? null : grantGraph(tuples, start));
	let facets = $state.raw<Facets>({ types: new Set(), relations: new Set() });
	const filters = $derived(facets.types.size + facets.relations.size);
	const graph = $derived(whole === null ? null : applyFacets(whole, facets));

	/** The catalog's name of each table and namespace, which the store holds by uuid. */
	const names = $derived(
		new Map(
			tuples.flatMap(({ object, name, relation, user }) => {
				if (!name) return [];
				// A tuple names its object, and the object's name tells the namespace it is in.
				const container = relation === 'parent' ? parentNamespaceOrNull(name) : null;
				const known: [string, string][] = [[object, name]];
				if (container !== null && user.startsWith('namespace:')) known.push([user, container]);
				return known;
			}),
		),
	);
	const roles = $derived(
		new Map(
			(whole?.nodes ?? [])
				.filter((n) => n.fgaType === 'role')
				.map((n) => [n.id, fetchStoredRole(n.label)]),
		),
	);

	function describe({ id, fgaType, label }: Pick<GraphNode, 'id' | 'fgaType' | 'label'>) {
		if (fgaType === 'user') {
			const key = principalKey(id);
			const { text, title } = principalLabel(key);
			return { kind: kindOfHolder(key), name: text, title: title ?? key };
		}
		if (fgaType === 'role')
			return {
				kind: 'role',
				name: roles.get(id)?.current?.name ?? roleIdInShort(label),
				title: id,
			};
		const place = { kind: fgaType, id: names.get(id) ?? label };
		const path = levelName(place);
		const last = path.lastIndexOf(' › ');
		return {
			kind: fgaType,
			name: ownName(place),
			note: last < 0 ? null : `in ${path.slice(0, last)}`,
			title: path,
		};
	}

	let selected = $state<string | null>(null);
	const shown = $derived(graph?.nodes.find((n) => n.id === selected) ?? null);
	/** Made again with each change of the graph, which moves its nodes. */
	const focus = $derived(graph !== null && shown !== null ? { id: shown.id } : null);

	function open(id: string): void {
		selected = id;
		if (start === null || opened.includes(id)) return;
		added = { start, nodes: [...opened.slice(1), id] };
	}

	function startAt(node: string): void {
		if (node === '' || node === from) return;
		selected = null;
		// eslint-disable-next-line svelte/no-navigation-without-resolve -- a query on the current page
		void goto(graphHref(node), { reset: false });
	}

	const startWords = $derived.by(() => {
		if (from === '') return '';
		if (start === null || absent) return objectWords(from);
		const { kind, name, title } = describe({
			id: start,
			fgaType: idType(start),
			label: start.slice(start.indexOf(':') + 1),
		});
		return start.startsWith('user:') || kind === 'role'
			? `${kind} ${name}`
			: `${kindWords(kind)} ${title}`;
	});

	function refresh(): void {
		// First, because a hop takes the tuples on its node from this read, which may have settled just before the change.
		for (const node of opened) fetchObjectTuples.refreshIfRead(node);
		for (const hop of hops) void hop.refresh();
	}
	liveRead(controlTick, refresh);
</script>

<div class="flex flex-wrap items-center gap-x-3 gap-y-2">
	<span class="text-muted-foreground">Around</span>
	<div class="w-80 max-w-full">
		<ObjectField
			bind:value={() => from, startAt}
			label="Draw the grants around"
			shown={startWords}
			people
		/>
	</div>
	<Popover.Root>
		<Popover.Trigger>
			{#snippet child({ props }: { props: Record<string, unknown> })}
				<Button size="sm" variant="secondary" disabled={whole === null} {...props}>
					<Filter aria-hidden="true" />
					{filters === 0 ? 'Filter' : `Filter (${filters})`}
				</Button>
			{/snippet}
		</Popover.Trigger>
		<Popover.Content align="start" class="w-60 p-3">
			{#if whole !== null && graph !== null}
				<FacetRail
					typeCounts={whole.typeCounts}
					relationCounts={whole.relationCounts}
					{facets}
					shown={graph.nodes.length}
					total={whole.nodes.length}
					onchange={(next) => (facets = next)}
				/>
			{/if}
		</Popover.Content>
	</Popover.Root>
	{#if filters > 0 && whole !== null && graph !== null}
		<span class="text-muted-foreground">
			{graph.nodes.length} of {whole.nodes.length} shown
		</span>
	{/if}
	<span class="text-muted-foreground">Click a name to open the grants around it.</span>
</div>

{#if absent}
	<Alert.Root variant="warning" size="sm">
		<Alert.Title>There is no {objectWords(from)} that you can see.</Alert.Title>
	</Alert.Root>
{:else if fromAnswer?.ok === false}
	<Alert.Root variant="destructive" size="sm">
		<Alert.Title>
			The grants around {objectWords(from)} could not be read: {refusalReason(
				fromAnswer.status,
				fromAnswer.detail,
			)}.
		</Alert.Title>
	</Alert.Root>
{:else if model?.ok === false}
	<Alert.Root variant="destructive" size="sm">
		<Alert.Title>
			The authorization model could not be read: {refusalReason(model.status, model.detail)}.
		</Alert.Title>
	</Alert.Root>
{:else}
	{#if failure?.ok === false}
		<Alert.Root live="assertive" variant="destructive" size="sm">
			<Alert.Title>
				Some grants could not be read: {refusalReason(failure.status, failure.detail)}.
				<Button variant="secondary" size="xs" onclick={refresh}>Try again</Button>
			</Alert.Title>
		</Alert.Root>
	{/if}
	{#if partial}
		<p class="text-muted-foreground m-0">
			A name here has more grants than were read, so the graph is not whole.
		</p>
	{/if}
	{#if graph === null}
		{#if failure === undefined && from !== ''}
			<Spinner label="Reading the grants…" showLabel />
		{/if}
	{:else}
		<!-- The canvas has no height of its own. It takes what the window has left under the lines above it, so that the
		     start, which stands in its middle, is on the screen. -->
		<div class="flex h-[max(26rem,calc(100vh-28.5rem))] gap-4">
			<div class="flex min-w-0 flex-1">
				<AccessCanvas {graph} {describe} {focus} around={start ?? ''} onopen={open} />
			</div>
			{#if shown !== null && dsl !== null && model?.ok}
				{#key shown.id}
					<Inspector
						node={shown.id}
						{...describe(shown)}
						catalogName={names.get(shown.id) ?? null}
						{dsl}
						conditions={model.data.conditions}
						onclose={() => (selected = null)}
						onchanged={refresh}
					/>
				{/key}
			{/if}
		</div>
	{/if}
{/if}
