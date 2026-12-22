<script lang="ts">
	// The access explorer: a graph of stored grants, with a query bar, a filter and an inspector. The graph
	// starts from one node with its first hop, and each node opened adds its own. The store is never read
	// whole.
	import { parentNamespaceOrNull } from '#lib/api/identifiers.ts';
	import * as Alert from '@ui-kit/core/alert';
	import { Badge } from '@ui-kit/core/badge';
	import { Button, buttonVariants } from '@ui-kit/core/button';
	import * as Collapsible from '@ui-kit/core/collapsible';
	import * as Popover from '@ui-kit/core/popover';
	import { cn } from '@ui-kit/core/utils';
	import { afterNavigate, goto } from '$app/navigation';
	import { onMount } from 'svelte';
	import { page } from '$app/state';
	import { Filter, RotateCcw, ShieldAlert } from '@lucide/svelte';
	import { namedObject, parseModelTypes } from '../access';
	import { accessMe, fetchAccessModel, fetchHop, fetchObjectTuples } from '../remote/access.api';
	import { Input } from '@ui-kit/core/input';
	import { fetchTables } from '#lib/data/remote/catalog.api.ts';
	import { SettledText } from '#lib/settled-text.svelte.ts';
	import { controlTick, liveRead } from '#lib/live/tick.svelte.ts';
	import AccessCanvas from './AccessCanvas.svelte';
	import { askAccess, type Verdict } from './access-query';
	import FacetRail from './FacetRail.svelte';
	import Inspector from './Inspector.svelte';
	import QueryBar from './QueryBar.svelte';
	import {
		applyFacets,
		type BuiltGraph,
		buildWholeGraph,
		asQueryKind,
		idType,
		isSubject,
		overlay,
		type QueryKind,
	} from './graph';
	import { buildModelGraph, definedRelations, subjectForms } from './model-graph';
	import { storeSubject } from './principal.ts';
	import { clearHistory, type HistoryEntry, loadHistory, recordQuery } from './history';

	const EMPTY: BuiltGraph = {
		nodes: [],
		edges: [],
		typeCounts: new Map(),
		relationCounts: new Map(),
	};

	const params = $derived(page.url.searchParams);
	// Each field is the URL's until someone types into it, and every navigation sets it again. So a new field
	// must also be written by `pushUrl`, or the view's own push would reset it.
	let kind = $derived<QueryKind>(asQueryKind(params.get('q')) ?? 'why');
	let user = $derived(params.get('user') ?? '');
	let relation = $derived(params.get('relation') ?? '');
	let object = $derived(params.get('object') ?? '');
	let objectType = $derived(params.get('type') ?? 'table');
	let depth = $derived(Number(params.get('depth') ?? '3') || 3);
	let seed = $derived(params.get('seed') ?? '');
	let selectedTypes = $derived(new Set((params.get('types') ?? '').split(',').filter(Boolean)));
	let selectedRelations = $derived(new Set((params.get('rels') ?? '').split(',').filter(Boolean)));
	/** `data` shows the stored grants, `model` what the model permits. */
	let view = $derived<'data' | 'model'>(params.get('view') === 'model' ? 'model' : 'data');
	let history = $state<HistoryEntry[]>([]);

	// The query string this component last wrote, so that its own navigation does not run the query again.
	let lastPushed: string | null = null;

	const activeFacets = $derived(selectedTypes.size > 0 || selectedRelations.size > 0);

	// `run=1` runs the query of a pasted link or a replayed history entry.
	afterNavigate(() => {
		const q = page.url.searchParams;
		if (q.toString() === lastPushed) return;
		if (seed) loadNeighbourhood(seed);
		if (q.get('run') === '1') void run();
	});

	function pushUrl(extra: Record<string, string>): void {
		const next = new URLSearchParams();
		const set = (key: string, value: string) => {
			if (value) next.set(key, value);
		};
		set('from', params.get('from') ?? '');
		set('q', kind);
		set('user', user.trim());
		set('relation', relation.trim());
		set('object', object.trim());
		set('type', objectType.trim());
		set('depth', String(depth));
		set('seed', seed);
		set('types', [...selectedTypes].join(','));
		set('rels', [...selectedRelations].join(','));
		set('view', view === 'model' ? 'model' : '');
		for (const [key, value] of Object.entries(extra)) set(key, value);
		lastPushed = next.toString();
		// eslint-disable-next-line svelte/no-navigation-without-resolve -- a query on the current page, and resolve() refuses one that does not start with /
		void goto(`?${lastPushed}`, { replace: true, reset: false });
	}

	let answer = $state<BuiltGraph | null>(null);
	let verdict = $state<Verdict | null>(null);
	let chain = $state<string[]>([]);
	let busy = $state(false);
	/** A query's own refusal or failure, cleared by the next run. */
	let queryFailure = $state<string | null>(null);
	let queryDenied = $state(false);
	let selected = $state<string | null>(null);

	/** Read once: the model changes only with a release. */
	const modelRead = fetchAccessModel();
	const model = $derived(modelRead.current?.ok ? modelRead.current.data : null);
	const dsl = $derived(model?.dsl ?? null);
	const modelTypes = $derived(dsl ? parseModelTypes(dsl) : []);
	/** `{condition: {parameter: type}}`, from which the grant dialog makes its inputs. */
	const modelConditions = $derived(model?.conditions ?? {});
	/** How many of the tables the reader may see are offered by name. */
	const OFFERED = 100;
	const tablesRead = fetchTables({ enough: OFFERED });
	const registry = $derived(
		tablesRead.current?.ok ? tablesRead.current.data.tables.map((t) => t.name) : [],
	);
	const objectText = new SettledText();
	/** The part of a table's or a namespace's name typed as the object; empty for any other type. */
	const objectName = $derived(
		/^(?:(?:table|namespace):)?([^:]*)$/.exec(objectText.settled)?.[1]?.trim() ?? '',
	);
	const namedRead = $derived(objectName ? fetchTables({ q: objectName, enough: OFFERED }) : null);
	const named = $derived(
		namedRead?.current?.ok ? namedRead.current.data.tables.map((t) => t.name) : null,
	);
	const moreTables = $derived(tablesRead.current?.ok === true && tablesRead.current.data.more);
	const meRead = accessMe();
	const me = $derived(meRead.current ?? null);

	/** A node's id is the tuple store's (`user:<id>`, `role:<id>`, `table:<uuid>`). */
	const meNode = $derived(me ? storeSubject(me.sub) : '');
	/** The node the graph starts from. */
	const from = $derived(params.get('from') ?? meNode);
	/** The nodes the reader opened beyond the start; they count only for the start they were opened from. */
	let opened = $state<{ from: string; nodes: string[] }>({ from: '', nodes: [] });
	const openNodes = $derived(
		from ? [from, ...(opened.from === from ? opened.nodes.filter((n) => n !== from) : [])] : [],
	);
	function openNode(node: string): void {
		if (!node || openNodes.includes(node)) return;
		opened = { from, nodes: [...(opened.from === from ? opened.nodes : []), node] };
	}
	const formsOf = (node: string) => (dsl ? subjectForms(dsl, idType(node)) : []);
	// Each open node's first hop: the tuples stored on it and those that name it.
	const hops = $derived(
		dsl === null ? [] : openNodes.map((node) => fetchHop({ node, forms: formsOf(node) })),
	);
	const hopsSettled = $derived(hops.every((h) => h.current !== undefined));
	const hopFailure = $derived(hops.map((h) => h.current).find((c) => c !== undefined && !c.ok));
	/** Every tuple in the open nodes' hops, each once. */
	const storeTuples = $derived.by(() => {
		const seen = new Set<string>();
		const out = [];
		for (const hop of hops) {
			const answer = hop.current;
			if (!answer?.ok) continue;
			for (const t of answer.data.tuples) {
				const key = `${t.user}|${t.relation}|${t.object}`;
				if (seen.has(key)) continue;
				seen.add(key);
				out.push(t);
			}
		}
		return out;
	});
	// The start is drawn even when no tuple names it.
	const neighbourhood = $derived.by((): BuiltGraph | null => {
		if (!from || !hopsSettled) return null;
		const built = buildWholeGraph(storeTuples);
		const nodes = built.nodes.some((n) => n.id === from)
			? built.nodes.map((n) => (n.id === from ? { ...n, role: 'focus' as const } : n))
			: [
					...built.nodes,
					{
						id: from,
						fgaType: idType(from),
						label: from,
						role: 'focus' as const,
						depth: 0,
						via: null,
					},
				];
		return { ...built, nodes };
	});
	const storeDenied = $derived(
		hopFailure !== undefined &&
			!hopFailure.ok &&
			(hopFailure.status === 401 || hopFailure.status === 403),
	);
	let fromDraft = $state('');
	/** Why the last start the reader named could not be opened, or null. */
	let startProblem = $state<string | null>(null);
	/** The types the store holds by uuid and a person names by name. */
	const NAMED_BY_UUID = new Set(['table', 'namespace', 'materialized_view']);
	const UUID = /^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/i;
	/**
	 * Start from a principal key, a stored subject or role, or a table or namespace by name. The tuples door
	 * resolves a name only in `object=`, so a name is looked up there first and its uuid read off the answer.
	 */
	async function startAt(named: string): Promise<void> {
		startProblem = null;
		const typed = named.trim();
		if (!typed) return;
		const colon = typed.indexOf(':');
		if (colon < 0) return startFrom(storeSubject(typed));
		const type = typed.slice(0, colon);
		const id = typed.slice(colon + 1);
		if (!NAMED_BY_UUID.has(type) || UUID.test(id)) return startFrom(typed);
		const answer = await fetchObjectTuples(typed);
		const held = answer.ok ? answer.data.tuples[0]?.object : undefined;
		if (held !== undefined) return startFrom(held);
		startProblem = answer.ok
			? `No ${type} ${id} that you can see.`
			: `The ${type} ${id} could not be read (HTTP ${answer.status}).`;
	}
	function startFrom(node: string): void {
		const next = new URLSearchParams(page.url.searchParams.toString());
		if (node && node !== meNode) next.set('from', node);
		else next.delete('from');
		lastPushed = null;
		// eslint-disable-next-line svelte/no-navigation-without-resolve -- a query on the current page, and resolve() refuses one that does not start with /
		void goto(`?${next.toString()}`, { replace: false, reset: false });
	}
	const modelDenied = $derived(
		modelRead.current?.ok === false &&
			(modelRead.current.status === 401 || modelRead.current.status === 403),
	);
	const denied = $derived(queryDenied || storeDenied || modelDenied);
	const failure = $derived(
		queryFailure ?? (hopFailure && !hopFailure.ok && !storeDenied ? hopFailure.detail : null),
	);
	/** The names the last query's answer gave its table and namespace objects (`table:<uuid>` → `db$t`). */
	let answerNames = $state.raw<ReadonlyMap<string, string>>(new Map());
	/** The current name of each table and namespace, which the store knows only by uuid. */
	const storeNames = $derived(
		new Map(storeTuples.flatMap((t) => (t.name ? [[t.object, t.name] as const] : []))),
	);
	const objectNames = $derived(new Map([...answerNames, ...storeNames]));
	/** An id as a person reads it: a named object as `<type>:<name>`, anything else as written. */
	const shown = (id: string): string => namedObject(id, objectNames.get(id));
	const truncated = $derived(hops.some((h) => h.current?.ok === true && h.current.data.truncated));

	onMount(() => {
		history = loadHistory();
		// Offer the reader's own principal key, which nobody types from memory.
		void meRead.then((parsed) => {
			if (parsed && !user.trim()) user = parsed.sub;
		});
	});

	liveRead(controlTick, () => {
		for (const hop of hops) void hop.refresh();
		void tablesRead.refresh();
	});

	const relationOptions = $derived(
		dsl
			? definedRelations(dsl, kind === 'what' ? objectType : idType(object || seed || 'table'))
			: [],
	);

	const assignableForSelected = $derived(
		dsl && selected ? definedRelations(dsl, idType(selected), true) : [],
	);

	/** The nodes offered as starts: the objects the graph shows, then registered tables. */
	const entryPoints = $derived.by(() => {
		const shownNow = [...new Set(storeTuples.flatMap((t) => [t.user, t.object]))]
			.filter((id) => !isSubject(id) && id !== from)
			.sort((a, b) => shown(a).localeCompare(shown(b)));
		// A registered table the graph already holds by its uuid is offered once, as that uuid object.
		const named = new Set(shownNow.map(shown));
		const fromRegistry = registry.map((t) => `table:${t}`).filter((id) => !named.has(id));
		return [...new Set([...shownNow, ...fromRegistry])].slice(0, 12);
	});

	const objectOptions = $derived.by(() => {
		const tables = named ?? registry;
		const namespaces = new Set(tables.map(parentNamespaceOrNull).filter((ns) => ns !== null));
		return [...tables.map((t) => `table:${t}`), ...[...namespaces].map((ns) => `namespace:${ns}`)];
	});

	/** Open `target` in the graph, or read it again when it is open. */
	function loadNeighbourhood(target: string): void {
		if (!target) return;
		const at = openNodes.indexOf(target);
		if (at < 0) openNode(target);
		else void hops[at]?.refresh();
	}

	function fail(res: { status: number; detail: string }): void {
		queryDenied = res.status === 401 || res.status === 403;
		queryFailure = queryDenied ? 'This surface is estate-admin only.' : res.detail;
	}

	async function run(): Promise<void> {
		if (busy) return;
		busy = true;
		queryFailure = null;
		verdict = null;
		chain = [];
		answer = null;
		try {
			const out = await askAccess(kind, { user, relation, object, objectType, depth }, storeNames);
			if (!out.ok) {
				fail(out);
				return;
			}
			answerNames = out.names;
			answer = out.answer;
			verdict = out.verdict;
			chain = out.chain;
			selected = out.selected;
			if (out.seed !== null) seed = out.seed;
			// Its first hop holds the tuples the answer rests on.
			if (out.selected) openNode(out.selected);
			if (out.note !== null) queryFailure = out.note;
		} finally {
			busy = false;
		}
	}

	const modelGraph = $derived(dsl ? buildModelGraph(dsl) : EMPTY);

	const composed = $derived(
		view === 'model' ? modelGraph : overlay(neighbourhood ?? EMPTY, answer),
	);
	const filtered = $derived(
		applyFacets(composed, { types: selectedTypes, relations: selectedRelations }),
	);

	/** The node the canvas centres on. A new object each click, so clicking the same start centres it again. */
	let focusTarget = $state<{ id: string } | null>(null);

	/** The stored tuples between the answer's nodes. The answer's own edges will not do as test tuples: one can
	 *  name a computed permission (`can_read_data`), which no tuple may hold. */
	const supportingTuples = $derived.by(() => {
		if (!answer) return [];
		const inAnswer = new Set(answer.nodes.map((n) => n.id));
		return storeTuples.filter((t) => inAnswer.has(t.user) && inAnswer.has(t.object));
	});

	/** Whether there is anything to clear. */
	const hasQuery = $derived(
		answer !== null ||
			verdict !== null ||
			selected !== null ||
			selectedTypes.size > 0 ||
			selectedRelations.size > 0 ||
			!!relation.trim() ||
			!!object.trim(),
	);

	/** Run a stored query again, as a pasted link would. */
	function replay(query: string): void {
		lastPushed = null;
		// eslint-disable-next-line svelte/no-navigation-without-resolve -- a query on the current page, and resolve() refuses one that does not start with /
		void goto(`?${query}`, { reset: false });
	}

	function clearAll(): void {
		kind = 'why';
		user = me?.sub ?? '';
		relation = '';
		object = '';
		objectType = 'table';
		depth = 3;
		seed = '';
		selected = null;
		selectedTypes = new Set();
		selectedRelations = new Set();
		answer = null;
		verdict = null;
		chain = [];
		queryFailure = null;
		lastPushed = '';
		// The navigation empties the subject, so it is set again after it.
		// eslint-disable-next-line svelte/no-navigation-without-resolve -- a query on the current page, and resolve() refuses one that does not start with /
		void goto('?', { replace: true, reset: false }).then(() => (user = me?.sub ?? ''));
	}

	function onNodeClick(event: { node: { id: string } }): void {
		selected = event.node.id;
		seed = event.node.id;
		loadNeighbourhood(event.node.id);
		pushUrl({ seed: event.node.id });
	}
</script>

<!-- 14.25rem is the height of what stands above this component. With less, the canvas's controls and legend fall
     below the viewport. On a phone the query above fills the screen, so the canvas has a height of its own. -->
<div class="flex flex-col gap-3 sm:h-[calc(100vh-14.25rem)]">
	<QueryBar
		bind:kind
		bind:user
		bind:relation
		bind:object={
			() => object,
			(next) => {
				object = next;
				objectText.type(next);
			}
		}
		bind:objectType
		bind:depth
		{busy}
		types={modelTypes}
		relations={relationOptions}
		subjects={['user:', 'role:']}
		objects={objectOptions}
		objectsNote={moreTables
			? `Only the first ${OFFERED} tables are offered as the object. Type part of a name to find another.`
			: null}
		onrun={() => {
			void run();
			pushUrl({ run: '1' });
			if (lastPushed) history = recordQuery(lastPushed);
		}}
	/>

	{#if hasQuery}
		<div class="flex items-center gap-2">
			<Button size="sm" variant="ghost" onclick={clearAll}>
				<RotateCcw size={12} /> Clear query
			</Button>
			<span class="text-muted-foreground text-[0.8125rem]">back to the graph from its start</span>
		</div>
	{/if}

	{#if history.length}
		<Collapsible.Root class="rounded-md border border-border px-2 py-1.5">
			<Collapsible.Trigger
				class={cn(buttonVariants({ variant: 'ghost', size: 'xs' }), 'w-full justify-start')}
			>
				Recent queries <span class="text-muted-foreground">({history.length})</span>
			</Collapsible.Trigger>
			<Collapsible.Content>
				<ul class="mt-1.5 flex flex-col gap-0.5">
					{#each history as entry (entry.query)}
						<li>
							<Button
								variant="ghost"
								size="xs"
								class="w-full justify-start font-mono"
								title={entry.label}
								onclick={() => replay(entry.query)}
							>
								<span class="truncate">{entry.label}</span>
							</Button>
						</li>
					{/each}
				</ul>
				<Button
					variant="ghost"
					size="xs"
					class="text-muted-foreground mt-1"
					onclick={() => (history = clearHistory())}
				>
					Clear history
				</Button>
			</Collapsible.Content>
		</Collapsible.Root>
	{/if}

	<div class="flex items-center gap-1.5" role="group" aria-label="Graph source">
		<Button
			size="sm"
			variant={view === 'data' ? 'default' : 'outline'}
			aria-pressed={view === 'data'}
			onclick={() => {
				view = 'data';
				pushUrl({});
			}}
		>
			Live data
		</Button>
		<Button
			size="sm"
			variant={view === 'model' ? 'default' : 'outline'}
			aria-pressed={view === 'model'}
			onclick={() => {
				view = 'model';
				pushUrl({});
			}}
		>
			Model schema
		</Button>
		<span class="text-muted-foreground text-[0.8125rem]">
			{view === 'model'
				? 'the types and the permissions they define — no stored grants involved'
				: 'who holds what in the live store right now'}
		</span>
	</div>

	<form
		class="flex flex-wrap items-center gap-2 text-[0.8125rem]"
		aria-label="Start the graph from"
		onsubmit={(e) => {
			e.preventDefault();
			void startAt(fromDraft);
			fromDraft = '';
		}}
	>
		<span class="text-muted-foreground">Starting from</span>
		<code class="bg-muted rounded px-1.5 py-0.5 font-mono" data-testid="graph-start"
			>{from ? shown(from) : 'no one: sign in, or name a node'}</code
		>
		<Input
			class="h-8 w-72 font-mono"
			placeholder="a principal key, role:<id>, or table:<name>"
			aria-label="A person, role or object to start from"
			bind:value={fromDraft}
		/>
		<Button size="sm" type="submit" disabled={!fromDraft.trim()}>Start here</Button>
		<span class="text-muted-foreground">Click a node to open what it holds and who holds it.</span>
		{#if startProblem}
			<Alert.Root
				variant="destructive"
				size="sm"
				class="basis-full"
				data-testid="graph-start-problem"
			>
				<Alert.Title>{startProblem}</Alert.Title>
			</Alert.Root>
		{/if}
	</form>

	<div class="flex flex-wrap items-center gap-1.5 text-[0.8125rem]">
		<span class="text-muted-foreground">Or start from:</span>
		{#if me}
			<Button
				size="sm"
				variant="outline"
				title="Your own principal — what the tuple store keys on"
				onclick={() => {
					user = me?.sub ?? '';
					kind = 'what';
					startFrom(meNode);
				}}
			>
				me{me.name ? ` (${me.name})` : ''}
			</Button>
		{/if}
		{#each entryPoints as entry (entry)}
			<Button
				size="sm"
				variant="outline"
				class="font-mono"
				title={entry}
				onclick={() => {
					object = entry;
					selected = entry;
					kind = 'who';
					focusTarget = { id: entry };
					void startAt(entry);
				}}
			>
				{shown(entry)}
			</Button>
		{:else}
			<span class="text-muted-foreground">
				nothing else to start from yet — open a node in the graph below
			</span>
		{/each}
	</div>

	{#if truncated}
		<Alert.Root variant="warning" size="sm">
			<Alert.Title>
				A node holds more tuples than this view loads — the graph is PARTIAL. Narrow it with the
				filter, or query for what you need.
			</Alert.Title>
		</Alert.Root>
	{/if}

	{#if denied}
		<Alert.Root variant="info">
			<ShieldAlert aria-hidden="true" />
			<Alert.Title>The authorization store is estate-admin only.</Alert.Title>
		</Alert.Root>
	{:else}
		{#if failure}
			<Alert.Root live="assertive" variant="destructive" size="sm"
				><Alert.Title>{failure}</Alert.Title></Alert.Root
			>
		{/if}

		<div class="flex items-center gap-2">
			<Popover.Root>
				<Popover.Trigger>
					{#snippet child({ props }: { props: Record<string, unknown> })}
						<Button size="sm" variant={activeFacets ? 'default' : 'outline'} {...props}>
							<Filter size={13} />
							Filter
							{#if activeFacets}
								<Badge variant="secondary" class="ml-1 font-mono">
									{filtered.nodes.length}/{composed.nodes.length}
								</Badge>
							{/if}
						</Button>
					{/snippet}
				</Popover.Trigger>
				<Popover.Content align="start" class="w-60 p-3">
					<FacetRail
						typeCounts={composed.typeCounts}
						relationCounts={composed.relationCounts}
						{selectedTypes}
						{selectedRelations}
						shown={filtered.nodes.length}
						total={composed.nodes.length}
						onchange={(next) => {
							selectedTypes = next.types;
							selectedRelations = next.relations;
							pushUrl({});
						}}
					/>
				</Popover.Content>
			</Popover.Root>
			{#if activeFacets}
				<span class="text-muted-foreground text-[0.8125rem]">
					{filtered.nodes.length} of {composed.nodes.length} nodes shown
				</span>
			{/if}
		</div>

		<div class="flex gap-4 max-sm:flex-col sm:min-h-0 sm:flex-1">
			<AccessCanvas
				graph={filtered}
				total={composed.nodes.length}
				names={objectNames}
				focus={focusTarget}
				fitTrigger={`${view}:${filtered.nodes.length}:${filtered.edges.length}`}
				litHops={answer ? chain.length : null}
				onnodeclick={onNodeClick}
			/>

			<Inspector
				{selected}
				selectedName={selected ? (objectNames.get(selected) ?? null) : null}
				{verdict}
				{chain}
				{dsl}
				assignableRelations={assignableForSelected}
				mySub={me?.sub ?? null}
				{supportingTuples}
				{modelConditions}
				onchanged={() => {
					loadNeighbourhood(seed);
				}}
			/>
		</div>
	{/if}
</div>
