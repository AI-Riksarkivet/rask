<script lang="ts">
	import Link from '#lib/Link.svelte';
	// A namespace's page. `scope` is its project, or null in the estate's own warehouse.
	import { GrantsPanel } from '#lib/access/grants-panel/index.ts';
	import { Subject } from '#lib/access/identity/index.ts';
	import { Boxes, Plus } from '@lucide/svelte';
	import * as Alert from '@ui-kit/core/alert';
	import { Button } from '@ui-kit/core/button';
	import * as Empty from '@ui-kit/core/empty';
	import { Spinner } from '@ui-kit/core/spinner';
	import { resolve } from '$app/paths';
	import { page } from '$app/state';
	import { untrack } from 'svelte';
	import { fetchTables } from '#lib/data/remote/catalog.api.ts';
	import DetailTabs from '#lib/data/DetailTabs.svelte';
	import NamespacePolicy from '#lib/data/NamespacePolicy.svelte';
	import ObjectLabels from '#lib/data/ObjectLabels.svelte';
	import TableDeclareForm from '#lib/data/TableDeclareForm.svelte';
	import WriteGateNote from '#lib/people/WriteGateNote.svelte';
	import { gatesFor } from '#lib/remote/my-permissions.svelte.ts';
	import {
		leafSegment,
		namespacesAbove,
		parentNamespace,
		warehouseOf,
	} from '#lib/api/identifiers.ts';
	import { plural } from '#lib/plural.ts';
	import { fetchManagedAccess } from '#lib/data/remote/access-objects.api.ts';
	import {
		describeNamespace,
		fetchNamespacePolicy,
		fetchNamespaceTasks,
	} from '#lib/data/remote/namespace.api.ts';
	import type { TrashEntry } from '#lib/data/remote/catalog.api.ts';
	import { newestDrop } from '#lib/data/trash.ts';
	import { formatZoned } from '@ui-kit/core/utils';
	import CatalogName from '#lib/data/CatalogName.svelte';
	import { fetchWarehouse, fetchWarehouseNamespaces } from '#lib/data/remote/warehouses.api.ts';
	import ConnectSnippets from '#lib/data/ConnectSnippets.svelte';
	import { catalogPath } from '#lib/catalog-trail.ts';
	import { namespaceHref, tableHref, type Scope } from '#lib/scope.ts';
	import DeactivatedWarehouse from './DeactivatedWarehouse.svelte';
	import ScopeCheck from './ScopeCheck.svelte';
	import ExistingAncestors from './ExistingAncestors.svelte';
	import { markMissing } from './missing-object.svelte.ts';

	let { scope, ns }: { scope: Scope; ns: string } = $props();

	// The chosen tab holds only for the namespace it was chosen on.
	let tabChoice = $state<{ for: string; value: string } | null>(null);
	const tab = $derived(tabChoice?.for === ns ? tabChoice.value : 'overview');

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
	const lastStatus = $derived(
		tablesAnswer === undefined ? 0 : tablesAnswer.ok ? 200 : tablesAnswer.status,
	);
	const unauthorized = $derived(tables === null && lastStatus === 401);
	const offline = $derived(tables === null && tablesAnswer !== undefined && lastStatus !== 401);

	const members = $derived((tables ?? []).filter((t) => parentNamespace(t) === ns).sort());
	/** How many tables lie beneath a namespace of this one, however deep. */
	const beneath = (child: string): number =>
		(tables ?? []).filter((t) => namespacesAbove(t).includes(child)).length;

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
	/** `null` when the listing failed. */
	const children = $derived.by((): string[] | null => {
		const res = childrenRead?.current;
		if (res === undefined) return [];
		return res.ok ? [...res.data.namespaces].sort() : null;
	});

	// Read only for a namespace the reader can see: the catalog refuses the rest.
	const governance = $derived(
		live
			? {
					policy: fetchNamespacePolicy({ namespace: ns }),
					managed: fetchManagedAccess({ kind: 'namespace', id: ns }),
				}
			: null,
	);
	const managed = $derived.by(() => {
		const res = governance?.managed.current;
		return res?.ok ? res.data.managed_access : null;
	});
	const gates = gatesFor(
		() => (live ? { kind: 'namespace', id: ns } : null),
		['can_create_table', 'can_delete'],
	);
	let declaring = $state(false);

	// With managed access even an owner, whom `can_delete` tells, cannot grant; the page says why.
	const grantsCentralized = $derived(managed === true && gates.may('can_delete'));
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
	<header class="text-muted-foreground mb-4 flex items-center gap-2">
		<Boxes size={15} />
		<CatalogName id={ns} kind="namespace" />
		<!-- A count would tell a reader who cannot see the namespace that it exists. -->
		{#if tables !== null && presence.kind === 'live'}
			<span class="text-sm" data-testid="namespace-count">{plural(tables.length, 'table')}</span>
		{/if}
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
	{:else if offline}
		<Alert.Root variant="destructive" size="sm" class="text-sm">
			<Alert.Title>The catalog could not be reached (HTTP {lastStatus}).</Alert.Title>
		</Alert.Root>
	{:else if presence.kind === 'dropped'}
		<Alert.Root variant="warning" class="my-6" data-testid="namespace-dropped">
			<Alert.Title>This namespace was dropped</Alert.Title>
			<Alert.Description>
				Dropped by <Subject value={presence.entry.dropped_by} />
				{`on ${formatZoned(presence.entry.dropped_at)}. ${presence.entry.expired ? 'It was recoverable until' : 'It stays recoverable until'} ${formatZoned(presence.entry.expires_at)}; its tables went with it.`}
			</Alert.Description>
		</Alert.Root>
		<ExistingAncestors {scope} kind="namespace" id={ns} />
	{:else if presence.kind === 'deactivated'}
		<DeactivatedWarehouse warehouse={warehouseOf(ns)} />
		<ExistingAncestors {scope} kind="namespace" id={ns} />
	{:else if presence.kind === 'not-visible'}
		<Empty.Root size="sm" align="start" data-testid="namespace-not-visible">
			<Empty.Title
				>No namespace {ns} that you can see: it does not exist, or you hold no grant on it.</Empty.Title
			>
			<Empty.Content><ExistingAncestors {scope} kind="namespace" id={ns} /></Empty.Content>
		</Empty.Root>
	{:else if presence.kind === 'unavailable'}
		<Alert.Root variant="destructive" size="sm" class="text-sm">
			<Alert.Title
				>Could not read namespace {ns} (HTTP {presence.status}): {presence.detail}</Alert.Title
			>
		</Alert.Root>
	{:else if tables === null || presence.kind === 'checking'}
		<Spinner label="Reading the namespace…" showLabel />
	{:else}
		<DetailTabs
			tabs={['overview', 'connect', 'access']}
			active={tab}
			onselect={(next) => (tabChoice = { for: ns, value: next })}
		/>
		<!-- Hidden on the other tabs, so that a policy being typed is kept. -->
		<div hidden={tab !== 'overview'}>
			<WriteGateNote gates={gates.all} />
			{#key ns}
				<ObjectLabels kind="namespace" id={ns} />
			{/key}
			{#if children === null}
				<section class="mb-7">
					<h2 class="mb-2 text-sm">Namespaces</h2>
					<Alert.Root variant="destructive" size="sm" class="text-sm">
						<Alert.Title>The namespaces under this one could not be listed.</Alert.Title>
					</Alert.Root>
				</section>
			{:else if children.length > 0}
				<section class="mb-7">
					<h2 class="mb-2 text-sm">Namespaces</h2>
					{@render list(
						children,
						(child) => namespaceHref(scope, child),
						(child) => plural(beneath(child), 'table'),
					)}
				</section>
			{/if}
			<section class="mb-7">
				<div class="mb-2 flex items-center gap-3">
					<h2 class="text-sm">Tables</h2>
					{#if gates.may('can_create_table')}
						<Button variant="outline" size="sm" class="ml-auto" onclick={() => (declaring = true)}>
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
				{#if members.length === 0}
					<Empty.Root size="sm" align="start">
						<Empty.Title
							>{tables.length === 0
								? 'No tables in this namespace that are visible to you.'
								: 'No table you can see lies directly in this namespace. The namespaces it holds have them.'}</Empty.Title
						>
					</Empty.Root>
				{:else}
					{@render list(members, (t) => tableHref(scope, t))}
				{/if}
			</section>

			{#if governance}
				{#key ns}
					<NamespacePolicy {ns} read={governance.policy} changeable={gates.may('can_delete')} />
				{/key}
			{/if}
		</div>
		{#if tab === 'connect'}
			<ConnectSnippets id={ns} kind="namespace" />
		{:else if tab === 'access'}
			<section class="mb-7">
				<h2 class="mb-2 text-sm">Access</h2>
				{#if grantsCentralized}
					<p class="text-muted-foreground border-border my-1 max-w-[78ch] border-l-2 pl-2 text-sm">
						Granting here is centralized. Owners of this namespace keep every other power and cannot
						hand out access; a grant manager on the warehouse above does that. Clearing it is theirs
						too: a policy you can switch off from inside is not a policy.
					</p>
				{/if}
				{#key ns}
					<GrantsPanel kind="namespace" id={ns} />
				{/key}
			</section>
		{/if}
	{/if}
</div>

{#snippet list(
	ids: readonly string[],
	href: (id: string) => string,
	note: ((id: string) => string) | null = null,
)}
	<ul class="m-0 list-none p-0">
		{#each ids as id (id)}
			<li class="border-border/45 hover:bg-muted flex items-baseline gap-3 border-b px-2.5 text-sm">
				<Link class="text-foreground flex-1 py-1.5 font-mono no-underline" href={href(id)}
					>{leafSegment(id)}</Link
				>
				{#if note}<span class="text-muted-foreground tabular-nums">{note(id)}</span>{/if}
			</li>
		{/each}
	</ul>
{/snippet}
