<script lang="ts">
	// A project's tables, or with `project={null}` the first tables the reader may see, which a search or a label narrows.
	import { Plus } from '@lucide/svelte';
	import { resolve } from '$app/paths';
	import { page } from '$app/state';
	import { untrack } from 'svelte';
	import * as Alert from '@ui-kit/core/alert';
	import { Button } from '@ui-kit/core/button';
	import { namespacesAbove, warehouseOf } from '#lib/api/identifiers.ts';
	import type { ProjectSummary } from '#lib/catalog.ts';
	import Link, { TEXT_LINK } from '#lib/Link.svelte';
	import { headActions } from '#lib/list/list-head.svelte.ts';
	import { ListView } from '#lib/list/list-view.svelte.ts';
	import { commitTick, liveRead } from '#lib/live/tick.svelte.ts';
	import ReadFailed from '#lib/ReadFailed.svelte';
	import { gateOf, judge } from '#lib/remote/my-permissions.svelte.ts';
	import { tableHref, warehouseHref, type Scope } from '#lib/scope.ts';
	import { LabelIndexRead } from './label-index.svelte.ts';
	import { ProjectIndexRead } from './project-index.svelte.ts';
	import { onlyProject, projectOf } from './project-of.ts';
	import { fetchTables, fetchTrash, type FoundTable } from './remote/catalog.api';
	import TableDeclareForm from './TableDeclareForm.svelte';
	import TablesTable from './TablesTable.svelte';
	import { joinNamespaces, joinTables, readNamespaces } from './warehouse-lists.ts';

	let {
		project: scope,
		warehouses = [],
		frame = 'page',
		hrefOf = tableHref,
	}: {
		project: string | null;
		/** The project's. */
		warehouses?: ProjectSummary['warehouses'];
		/** Where a table’s row leads; its own page unless given. */
		hrefOf?: (scope: Scope, table: string) => string;
		/** `panel` for the workbench. */
		frame?: 'page' | 'panel';
	} = $props();

	/** How many tables are listed where they are not a project's. */
	const FIRST = 100;

	const view = new ListView(untrack(() => (frame === 'page' ? 'address' : 'memory')));

	const warehouseIds = $derived(warehouses.map((w) => w.id));
	const lists = $derived.by(() => {
		if (scope !== null) return warehouseIds.map((warehouse) => ({ warehouse }));
		const wanted = view.picks('label');
		const q = view.q || undefined;
		// The catalog finds by one label at a time.
		return wanted.length === 0
			? [{ q, enough: FIRST }]
			: wanted.map((label) => ({ q, label, enough: FIRST }));
	});
	const listsKey = $derived(JSON.stringify(lists));

	// The rows are what the shared reads hold, never a copy of an answer, because a write made elsewhere changes them too:
	// an Undo is pressed in a message that outlives the page it came from. The workbench mounts this again each time its
	// tab is shown, and the reads then still hold the last rows.
	const reads = $derived(lists.map((list) => fetchTables(list)));
	const answer = $derived(joinTables(reads.map((read) => read.current)));
	type Listed = { tables: FoundTable[]; more: boolean };
	/** Each table once, by name: one that carries two of the labels is found twice. */
	const listed = (tables: readonly FoundTable[], more: boolean): Listed => {
		const byName = [...new Map(tables.map((t) => [t.name, t])).values()].sort((a, b) =>
			a.name < b.name ? -1 : 1,
		);
		if (scope !== null) return { tables: byName, more };
		return { tables: byName.slice(0, FIRST), more: more || byName.length > FIRST };
	};
	// The last answer, and the `listsKey` it answers. Not reactive: only the derived below writes it.
	let last: { of: string; found: Listed } | null = null;
	/** What was read last. It stays while another search or label is read. */
	const shown = $derived.by(() => {
		if (answer?.ok) last = { of: listsKey, found: listed(answer.data.tables, answer.data.more) };
		else if (answer !== undefined) last = null;
		return last;
	});
	const tables = $derived(shown?.found.tables ?? null);
	const failure = $derived(answer?.ok === false ? answer : null);
	const unauthorized = $derived(failure?.status === 401);
	/** Whether the rows on screen still answer an earlier search or label. */
	const answering = $derived(shown !== null && shown.of !== listsKey);

	const projects = new ProjectIndexRead();

	// A table is added to a namespace, so the namespaces are asked: those directly under the project's warehouses, and
	// those that hold a table listed here. A deactivated warehouse takes no table.
	const CREATE = 'can_create_table';
	const namespaceReads = $derived(readNamespaces(warehouseIds));
	/** Undefined until the warehouses are read. */
	const listedNamespaces = $derived(joinNamespaces(namespaceReads)?.namespaces);
	const deactivated = $derived(
		scope === null
			? projects.index?.deactivated
			: new Set(warehouses.filter((w) => w.status === 'deactivated').map((w) => w.id)),
	);
	/** Empty until every read has answered, so that they are one question. */
	const namespaces = $derived.by(() => {
		if (tables === null || listedNamespaces === undefined || deactivated === undefined) return [];
		const found = new Set([...listedNamespaces, ...tables.flatMap((t) => namespacesAbove(t.name))]);
		return [...found].filter((ns) => !deactivated.has(warehouseOf(ns))).sort();
	});
	$effect(() => {
		judge(namespaces.map((id) => ({ kind: 'namespace' as const, id, relations: [CREATE] })));
	});
	const createGates = $derived(namespaces.map((id) => gateOf({ kind: 'namespace', id }, CREATE)));
	const declarable = $derived(namespaces.filter((_, i) => createGates[i] === 'allowed'));

	let declaring = $state(false);

	const labels = new LabelIndexRead(() =>
		scope === null ? projects.visible.state : onlyProject(projects.visible.state, scope),
	);

	const trashReads = $derived(
		warehouseIds.map((warehouse) => ({ warehouse, read: fetchTrash({ warehouse }) })),
	);
	/** The warehouses with a dropped table that can still be restored. */
	const withDropped = $derived(
		trashReads
			.filter(({ read }) => {
				const trash = read.current;
				return trash?.ok && trash.data.objects.some((o) => o.kind === 'table' && !o.expired);
			})
			.map(({ warehouse }) => warehouse),
	);

	async function loadTables(): Promise<void> {
		await Promise.all(lists.map((list) => fetchTables(list)));
	}

	// The commit feed, because only an estate admin may read the control feed.
	liveRead(commitTick, () => {
		void loadTables();
		// The labels are read again with the projects.
		void (scope === null ? projects.load() : projects.visible.load());
		readNamespaces(warehouseIds);
	});

	headActions(() => declareButton);
</script>

{#snippet declareButton()}
	{#if declarable.length > 0}
		<Button onclick={() => (declaring = true)}>
			<Plus aria-hidden="true" /> Declare table
		</Button>
	{/if}
{/snippet}

{#snippet dropped()}
	{#each withDropped as warehouse (warehouse)}
		<Link class={TEXT_LINK} href={warehouseHref(scope, warehouse)}
			>Dropped tables{withDropped.length > 1 ? ` in ${warehouse}` : ''}</Link
		>
	{/each}
{/snippet}

<div class={['min-w-0', { 'p-3': frame === 'panel' }]}>
	{#if frame === 'panel'}
		<header class="mb-4 flex flex-wrap items-center gap-3">
			<h2 class="text-base">Tables</h2>
			<span class="text-muted-foreground text-sm"
				>The tables you may see, each with its project.</span
			>
			<div class="ml-auto">{@render declareButton()}</div>
		</header>
	{/if}

	<TableDeclareForm
		open={declaring && !unauthorized}
		namespaces={declarable}
		partial
		onclose={() => (declaring = false)}
		onchanged={loadTables}
	/>

	{#if unauthorized}
		<Alert.Root variant="warning" size="sm" class="text-sm">
			<Alert.Title>
				You are signed out. <a
					class="underline"
					href={resolve(`auth/login?redirect=${encodeURIComponent(page.url.pathname)}`)}>Sign in</a
				> to see the tables.
			</Alert.Title>
		</Alert.Root>
	{:else if failure}
		<ReadFailed what="The tables" {failure} onretry={() => void loadTables()} />
	{:else}
		<TablesTable
			tables={answering && tables?.length === 0 ? null : tables}
			more={shown?.found.more === true}
			{view}
			{labels}
			projectOf={(id) => scope ?? (projects.index ? projectOf(projects.index, id) : null)}
			columns={scope === null ? ['project', 'namespace'] : ['namespace']}
			found={scope === null}
			refreshing={answering || reads.some((read) => read.loading)}
			none="No tables visible to you. The list holds only the tables you have access to: ask a project admin for access{declarable.length >
			0
				? ', or declare one'
				: ''}."
			beside={dropped}
			{hrefOf}
		/>
	{/if}
</div>
