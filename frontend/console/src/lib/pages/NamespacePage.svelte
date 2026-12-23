<script lang="ts">
	// A namespace's page. `scope` is its project, or null in the estate's own warehouse.
	import ObjectAccess from '#lib/access/ObjectAccess.svelte';

	import { Plus } from '@lucide/svelte';
	import * as Alert from '@ui-kit/core/alert';
	import { Button } from '@ui-kit/core/button';
	import * as Empty from '@ui-kit/core/empty';
	import { Spinner } from '@ui-kit/core/spinner';
	import { resolve } from '$app/paths';
	import { page } from '$app/state';
	import { untrack } from 'svelte';
	import { fetchTables } from '#lib/data/remote/catalog.api.ts';
	import { addressTab } from '#lib/data/address-tab.svelte.ts';
	import DetailTabs from '#lib/data/DetailTabs.svelte';
	import NamespaceCounts from '#lib/data/NamespaceCounts.svelte';
	import NamespacePolicy from '#lib/data/NamespacePolicy.svelte';
	import NamespaceSettings from '#lib/data/NamespaceSettings.svelte';
	import ObjectLabels from '#lib/data/ObjectLabels.svelte';
	import { LabelIndexRead } from '#lib/data/label-index.svelte.ts';
	import { VisibleProjects } from '#lib/data/project-index.svelte.ts';
	import TablesTable from '#lib/data/TablesTable.svelte';
	import { ListView } from '#lib/list/list-view.svelte.ts';
	import { commitTick, liveRead } from '#lib/live/tick.svelte.ts';
	import TableDeclareForm from '#lib/data/TableDeclareForm.svelte';
	import { gatesFor } from '#lib/remote/my-permissions.svelte.ts';
	import { parentNamespace, warehouseOf } from '#lib/api/identifiers.ts';
	import { countOf } from '#lib/plural.ts';

	import {
		describeNamespace,
		fetchNamespacePolicy,
		fetchNamespaceTasks,
	} from '#lib/data/remote/namespace.api.ts';
	import type { TrashEntry } from '#lib/data/remote/catalog.api.ts';
	import { newestDrop } from '#lib/data/trash.ts';
	import ObjectHead from '#lib/data/ObjectHead.svelte';
	import Trash from '#lib/data/Trash.svelte';
	import Dropped from '#lib/data/Dropped.svelte';

	import { fetchWarehouse, fetchWarehouseNamespaces } from '#lib/data/remote/warehouses.api.ts';
	import ConnectSnippets from '#lib/data/ConnectSnippets.svelte';
	import { catalogPath } from '#lib/catalog-trail.ts';
	import type { Scope } from '#lib/scope.ts';
	import DeactivatedWarehouse from './DeactivatedWarehouse.svelte';
	import ScopeCheck from './ScopeCheck.svelte';
	import ExistingAncestors from './ExistingAncestors.svelte';
	import { markMissing } from './missing-object.svelte.ts';
	import NothingHere from '#lib/NothingHere.svelte';
	import ReadFailed from '#lib/ReadFailed.svelte';

	let { scope, ns }: { scope: Scope; ns: string } = $props();

	const TABS = ['overview', 'connect', 'access'] as const;
	const address = addressTab(TABS);
	const tab = $derived(address.active);

	// One derived, so that the reads go out together: apart, each would wait for the markup that uses it, which waits for
	// another's answer. The child listing is left out while the last describe says that the reader cannot see the
	// namespace, because it would be refused.
	const reads = $derived.by(() => {
		const describe = describeNamespace(ns);
		const kept = untrack(() => describe.current);
		return {
			tables: fetchTables({ namespace: ns }),
			describe,
			children: kept === undefined || kept.ok ? fetchWarehouseNamespaces(ns) : null,
			warehouse: fetchWarehouse(warehouseOf(ns)),
		};
	});
	const tablesRead = $derived(reads.tables);
	const tablesAnswer = $derived(tablesRead.current);
	const tables = $derived(tablesAnswer?.ok ? tablesAnswer.data.tables.map((t) => t.name) : null);
	const failure = $derived(tablesAnswer?.ok === false ? tablesAnswer : null);
	const unauthorized = $derived(failure?.status === 401);

	/** The tables directly in this one. */
	const members = $derived(
		tablesAnswer?.ok
			? tablesAnswer.data.tables
					.filter((t) => parentNamespace(t.name) === ns)
					.sort((a, b) => (a.name < b.name ? -1 : 1))
			: null,
	);

	const view = new ListView();
	const visible = new VisibleProjects();
	// Only its project defines the labels of what is in it, and someone who is no member may not read them.
	const labels = new LabelIndexRead(() =>
		visible.state.kind === 'ready'
			? { kind: 'ready', ids: new Set([...visible.state.ids].filter((id) => id === scope)) }
			: visible.state,
	);
	liveRead(commitTick, () => visible.load());

	// A 403 and a 404 both mean a namespace the reader cannot see, or one in a deactivated warehouse; a trash record tells
	// that it was dropped. Any other failure says nothing about the namespace.
	// The read and its answer are separate deriveds, because a derived does not track the state of a read that it
	// created itself.
	const describeRead = $derived(reads.describe);
	const described = $derived(describeRead.current);
	const refused = $derived(
		described !== undefined && !described.ok && [403, 404].includes(described.status),
	);
	const warehouseRead = $derived(reads.warehouse);
	const warehouse = $derived(warehouseRead.current);
	const deactivated = $derived(warehouse?.ok === true && warehouse.data.status === 'deactivated');
	const tasksRead = $derived(refused && !deactivated ? fetchNamespaceTasks(ns) : null);
	type Presence =
		| { kind: 'checking' }
		| { kind: 'live' }
		| { kind: 'deactivated' }
		| { kind: 'dropped'; entry: TrashEntry }
		| { kind: 'not-visible' }
		| { kind: 'unavailable'; status: number; detail: string };
	const presence = $derived.by((): Presence => {
		if (described === undefined) return { kind: 'checking' };
		if (described.ok) return { kind: 'live' };
		if (!refused)
			return { kind: 'unavailable', status: described.status, detail: described.detail };
		if (deactivated) return { kind: 'deactivated' };
		const tasks = tasksRead?.current;
		if (tasks === undefined || warehouse === undefined) return { kind: 'checking' };
		const entry = tasks.ok ? newestDrop(tasks.data) : undefined;
		return entry ? { kind: 'dropped', entry } : { kind: 'not-visible' };
	});
	const live = $derived(presence.kind === 'live');

	const childrenRead = $derived(reads.children ?? (live ? fetchWarehouseNamespaces(ns) : null));
	const childrenAnswer = $derived(childrenRead?.current);
	const children = $derived(childrenAnswer?.ok ? [...childrenAnswer.data.namespaces].sort() : []);

	// Read only for a namespace the reader can see: the catalog refuses the rest.
	const policyRead = $derived(live ? fetchNamespacePolicy({ namespace: ns }) : null);
	const gates = gatesFor(() => (live ? { kind: 'namespace', id: ns } : null), ['can_create_table']);
	let declaring = $state(false);

	$effect(() =>
		markMissing(
			scope,
			'namespace',
			ns,
			presence.kind === 'dropped' || presence.kind === 'not-visible',
		),
	);
</script>

<svelte:head><title>{catalogPath(ns)} · namespaces · rask</title></svelte:head>
<ScopeCheck {scope} kind="namespace" id={ns} />

<div class="min-w-0 px-6 py-6">
	<header class="mb-4">
		<ObjectHead id={ns} kind="namespace">
			{#snippet beside()}
				<!-- A count would tell a reader who cannot see the namespace that it exists. -->
				{#if tables !== null && live}
					<span data-testid="namespace-count">{countOf(tables.length, 'table')}</span>
				{/if}
			{/snippet}
			{#snippet actions()}
				{#if live}
					{#key ns}<NamespaceSettings {ns} {scope} />{/key}
				{/if}
			{/snippet}
		</ObjectHead>
	</header>

	{#if unauthorized}
		<Alert.Root variant="warning" size="sm" class="text-sm">
			<Alert.Title>
				You are signed out. <a
					class="underline"
					href={resolve(`auth/login?redirect=${encodeURIComponent(page.url.pathname)}`)}>Sign in</a
				> to see this namespace.
			</Alert.Title>
		</Alert.Root>
	{:else if failure}
		<ReadFailed what="The namespace" {failure} onretry={() => void tablesRead.refresh()} />
	{:else if presence.kind === 'dropped'}
		<div class="flex flex-col gap-4">
			{#key presence.entry.uuid}
				<Dropped entry={presence.entry} onrestored={() => describeRead.catch(() => undefined)} />
			{/key}
			<ExistingAncestors {scope} kind="namespace" id={ns} />
		</div>
	{:else if presence.kind === 'deactivated'}
		<div class="flex flex-col gap-4">
			<DeactivatedWarehouse warehouse={warehouseOf(ns)} />
			<ExistingAncestors {scope} kind="namespace" id={ns} />
		</div>
	{:else if presence.kind === 'not-visible'}
		<Empty.Root size="sm" align="start" data-testid="namespace-not-visible">
			<Empty.Title
				>No namespace {ns} that you can see: it does not exist, or you hold no grant on it.</Empty.Title
			>
			<Empty.Content><ExistingAncestors {scope} kind="namespace" id={ns} /></Empty.Content>
		</Empty.Root>
	{:else if presence.kind === 'unavailable'}
		<ReadFailed
			what="The namespace"
			failure={presence}
			onretry={() => void reads.describe.refresh()}
		/>
	{:else if tables === null || presence.kind === 'checking'}
		<Spinner label="Reading the namespace…" showLabel />
	{:else}
		<DetailTabs tabs={[...TABS]} active={tab} onselect={address.select} />
		{#if tab === 'overview'}
			{#if childrenAnswer?.ok === false}
				<section class="mb-7">
					<h2 class="mb-2 text-base">Namespaces</h2>
					<ReadFailed
						what="The namespaces in this one"
						failure={childrenAnswer}
						onretry={() => void childrenRead?.refresh()}
					/>
				</section>
			{:else if children.length > 0}
				<section class="mb-7">
					<h2 class="mb-2 text-base">Namespaces</h2>
					<NamespaceCounts {scope} namespaces={children} {tables} label="Namespaces in this one" />
				</section>
			{/if}
			<section class="mb-7">
				<div class="mb-2 flex items-center gap-3">
					<h2 class="text-base">Tables</h2>
					{#if gates.may('can_create_table')}
						<Button
							variant="secondary"
							size="sm"
							class="ml-auto"
							onclick={() => (declaring = true)}
						>
							<Plus size={12} /> Declare table
						</Button>
					{/if}
				</div>

				{#key ns}
					<TableDeclareForm
						open={declaring}
						namespaces={[ns]}
						onclose={() => (declaring = false)}
					/>
				{/key}
				{#if members === null || members.length === 0}
					<NothingHere>
						{tables.length === 0
							? 'No tables in this namespace that are visible to you.'
							: 'No table you can see lies directly in this namespace. The namespaces it holds have them.'}
					</NothingHere>
				{:else}
					{#key ns}
						<TablesTable
							tables={members}
							{view}
							{labels}
							projectOf={() => scope}
							refreshing={tablesRead.loading}
							none=""
						/>
					{/key}
				{/if}
			</section>

			<Trash warehouse={warehouseOf(ns)} namespace={ns} {scope} />

			<div class="mb-7">
				{#key ns}
					<ObjectLabels kind="namespace" id={ns} changeable={false} />
				{/key}
			</div>
			{#if policyRead}
				{#key ns}
					<NamespacePolicy {ns} read={policyRead} changeable={false} />
				{/key}
			{/if}
		{:else if tab === 'connect'}
			<ConnectSnippets id={ns} kind="namespace" />
		{:else if tab === 'access'}
			<section class="mb-7">
				<h2 class="mb-2 text-base">Access</h2>
				{#key ns}
					<ObjectAccess kind="namespace" id={ns} />
				{/key}
			</section>
		{/if}
	{/if}
</div>
