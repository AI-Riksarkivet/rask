<script lang="ts">
	import Link from '#lib/Link.svelte';
	// A namespace's page, under its project (`/projects/<p>/namespaces/<id>`) or under `/estate/` for one
	// in the estate's own warehouse — the namespace detail page (sweep group 3): the catalog's namespace-scoped
	// governance surfaces (its Access tab + maintenance policy set/describe/delete).
	// Header (id + table count from the registry the /namespaces page already derives from), the
	// Access tab (`GrantsPanel`), and the maintenance-policy section (`NamespacePolicy`). Same
	// stack-mode states as the registry — governed without a session ⇒ sign-in, unreachable ⇒ retrying.
	//
	// Every read is held through the read layer, one instance per namespace, so a navigation reads the
	// new namespace's instances with no latest-wins guard to hand-write; what the reader opened or typed
	// (the tab, the policy editor) is keyed by the namespace, so none of it survives
	// into the next one.
	import { GrantsPanel } from '#lib/access/grants-panel/index.ts';
	import { Subject } from '#lib/access/identity/index.ts';
	import { Boxes } from '@lucide/svelte';
	import * as Alert from '@riksarkivet/ui/alert';
	import * as Empty from '@riksarkivet/ui/empty';
	import { Spinner } from '@riksarkivet/ui/spinner';
	import { resolve } from '$app/paths';
	import { page } from '$app/state';
	import { untrack } from 'svelte';
	import { fetchTables } from '#lib/data/remote/catalog.api.ts';
	import DetailTabs from '#lib/data/DetailTabs.svelte';
	import NamespacePolicy from '#lib/data/NamespacePolicy.svelte';
	import ObjectLabels from '#lib/data/ObjectLabels.svelte';
	import { leafSegment, parentNamespace } from '#lib/api/identifiers.ts';
	import { fetchManagedAccess, fetchMyPermissions } from '#lib/data/remote/access-objects.api.ts';
	import {
		describeNamespace,
		fetchNamespacePolicy,
		fetchNamespaceTasks,
	} from '#lib/data/remote/namespace.api.ts';
	import type { TrashEntry } from '#lib/data/remote/catalog.api.ts';
	import { formatZoned } from '@riksarkivet/ui/utils';
	import CatalogName from '#lib/data/CatalogName.svelte';
	import { fetchWarehouseNamespaces } from '#lib/data/remote/warehouses.api.ts';
	import ConnectSnippets from '#lib/data/ConnectSnippets.svelte';
	import { catalogPath } from '#lib/catalog-trail.ts';
	import { namespaceHref, tableHref, type Scope } from '#lib/scope.ts';
	import ScopeCheck from './ScopeCheck.svelte';
	import ExistingAncestors from './ExistingAncestors.svelte';
	import { markMissing } from './missing-object.svelte.ts';

	let { scope, ns }: { scope: Scope; ns: string } = $props();

	// The FGA view lives on an Access TAB (overview stays the default), and the overview carries the
	// namespace's labels. The choice holds for the namespace it was made on.
	let tabChoice = $state<{ for: string; value: string } | null>(null);
	const tab = $derived(tabChoice?.for === ns ? tabChoice.value : 'overview');

	// The registry, the describe and the child listing go out together on each namespace the page shows.
	// A read held in a derivation goes out when the markup first reads it, and each of these is read only
	// in a branch another's answer decides, so held apart they would go out one after another. The child
	// listing is skipped while the describe's kept answer already says this caller cannot see the
	// namespace (its listing would be refused), and asked for once a fresh describe says it can. The
	// registry is one shared instance, so the call re-reads it unless a read is out or just settled.
	const reads = $derived.by(() => {
		const describe = describeNamespace(ns);
		const kept = untrack(() => describe.current);
		return {
			tables: fetchTables(),
			describe,
			children: kept === undefined || kept.ok ? fetchWarehouseNamespaces(ns) : null,
		};
	});
	const tablesRead = $derived(reads.tables);
	const tablesAnswer = $derived(tablesRead.current);
	const tables = $derived(tablesAnswer?.ok ? tablesAnswer.data.tables : null);
	const lastStatus = $derived(
		tablesAnswer === undefined ? 0 : tablesAnswer.ok ? 200 : tablesAnswer.status,
	);
	const unauthorized = $derived(tables === null && lastStatus === 401);
	const offline = $derived(tables === null && tablesAnswer !== undefined && lastStatus !== 401);

	// The namespace's member tables, grouped the way the registry groups them — through the SAME helper
	// (`parentNamespace`, every segment but the last), not a local re-implementation of it: a copy that
	// split on the FIRST delimiter would compare a nested namespace's top-level ancestor against `ns`.
	const members = $derived((tables ?? []).filter((t) => parentNamespace(t) === ns).sort());

	/** When a trash record's drop was made. */
	const droppedMs = (entry: TrashEntry): number => Date.parse(entry.dropped_at);

	/** The newest of a name's trash records: a name dropped twice keeps a record per drop. */
	const newestDrop = (entries: readonly TrashEntry[]): TrashEntry | undefined =>
		entries.reduce<TrashEntry | undefined>(
			(newest, entry) =>
				newest === undefined || droppedMs(entry) > droppedMs(newest) ? entry : newest,
			undefined,
		);

	// Whether the namespace is there before its governance is read. A describe the catalog refuses (403)
	// or does not find (404) is a namespace this caller cannot see: dropped, never there, or theirs to see
	// no more. Its trash record, when the caller may read one, says it was dropped; without one the page
	// says it cannot show the namespace, and asks for none of its governance, every read of which would
	// be refused. A describe that failed any other way (a 5xx, an unreachable catalog) claims nothing.
	// The read is held in its own derivation and read in another: a read created inside the derivation
	// that reads it would not be tracked by it.
	const describeRead = $derived(reads.describe);
	const described = $derived(describeRead.current);
	const refused = $derived(
		described !== undefined && !described.ok && [403, 404].includes(described.status),
	);
	const tasksRead = $derived(refused ? fetchNamespaceTasks(ns) : null);
	type Presence =
		| { kind: 'checking' }
		| { kind: 'live' }
		| { kind: 'dropped'; entry: TrashEntry }
		| { kind: 'not-visible' }
		| { kind: 'unavailable'; status: number; detail: string };
	const presence = $derived.by((): Presence => {
		if (described === undefined) return { kind: 'checking' };
		if (described.ok) return { kind: 'live' };
		if (!refused)
			return { kind: 'unavailable', status: described.status, detail: described.detail };
		const tasks = tasksRead?.current;
		if (tasks === undefined) return { kind: 'checking' };
		const entry = tasks.ok ? newestDrop(tasks.data) : undefined;
		return entry ? { kind: 'dropped', entry } : { kind: 'not-visible' };
	});
	const live = $derived(presence.kind === 'live');

	/** The namespaces directly under this one (the spec's ListNamespaces on its id), so a table in a nested
	 *  namespace is reached from its warehouse through every namespace above it. `null`: the listing failed,
	 *  said so on the page, never read as "none". */
	const childrenRead = $derived(reads.children ?? (live ? fetchWarehouseNamespaces(ns) : null));
	const children = $derived.by((): string[] | null => {
		const res = childrenRead?.current;
		if (res === undefined) return [];
		return res.ok ? [...res.data.namespaces].sort() : null;
	});

	// The governance reads, issued together, in this order, and only for a namespace the caller can
	// see: the policy; what the SIGNED-IN caller may do here (the catalog's self-view: a single-table
	// grantee reaches this page through upward visibility, so an ungated `Set policy` would be a button
	// that exists solely to fail); and whether granting here is CENTRALIZED (`perms` says what the caller
	// may do, this says WHY, since an owner whose grant controls vanished is otherwise looking at a bug).
	const governance = $derived(
		live
			? {
					policy: fetchNamespacePolicy({ namespace: ns }),
					perms: fetchMyPermissions({ kind: 'namespace', id: ns }),
					managed: fetchManagedAccess({ kind: 'namespace', id: ns }),
				}
			: null,
	);
	// `null` means "not answered yet", which is NOT "denied": treating it as denied would hide an
	// owner's own controls on every first paint. A failed read stays unanswered.
	const perms = $derived.by(() => {
		const res = governance?.perms.current;
		return res?.ok ? res.data.permissions : null;
	});
	const managed = $derived.by(() => {
		const res = governance?.managed.current;
		return res?.ok ? res.data.managed_access : null;
	});
	// The one case worth naming separately: the caller owns this namespace, and granting is still
	// denied. That is managed access doing its job.
	const grantsCentralized = $derived(managed === true && perms?.can_delete === true);
	// While the namespace is missing or hidden, the shell's breadcrumb links only the ancestors that exist.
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
		<!-- Counted only for a namespace the caller can see: a count beside "no namespace you can see"
		     would describe one. -->
		{#if tables !== null && presence.kind === 'live'}
			<span class="text-sm" data-testid="namespace-count"
				>{members.length} table{members.length === 1 ? '' : 's'}</span
			>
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
				{`on ${formatZoned(presence.entry.dropped_at)}. It stays recoverable until ${formatZoned(presence.entry.expires_at)}; its tables went with it.`}
			</Alert.Description>
		</Alert.Root>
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
		<!-- Goal cond 3: overview (default) | connect | access. -->
		<DetailTabs
			tabs={['overview', 'connect', 'access']}
			active={tab}
			onselect={(next) => (tabChoice = { for: ns, value: next })}
		/>
		<!-- The overview is HIDDEN on the other tabs, not unmounted, so a policy draft being typed
		     survives a trip to another tab; `{#key ns}` still resets it on a namespace navigation. -->
		<div hidden={tab !== 'overview'}>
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
					{@render list(children, (child) => namespaceHref(scope, child))}
				</section>
			{/if}
			<section class="mb-7">
				<h2 class="mb-2 text-sm">Tables</h2>
				{#if members.length === 0}
					<Empty.Root size="sm" align="start">
						<Empty.Title>No tables in this namespace that are visible to you.</Empty.Title>
					</Empty.Root>
				{:else}
					{@render list(members, (t) => tableHref(scope, t))}
				{/if}
			</section>

			{#if governance}
				{#key ns}
					<NamespacePolicy {ns} read={governance.policy} {perms} />
				{/key}
			{/if}
		</div>
		{#if tab === 'connect'}
			<ConnectSnippets id={ns} kind="namespace" />
		{:else if tab === 'access'}
			<section class="mb-7">
				<h2 class="mb-2 text-sm">Access</h2>
				<!-- Managed access is a POLICY, and an unexplained absence is indistinguishable from a
				     bug. Shown only once the read has landed and only when it actually explains
				     something the caller can see: they own this namespace and granting is still denied.
				     Anyone without the owner's access already gets that message and does not need a
				     second reason. -->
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

{#snippet list(ids: readonly string[], href: (id: string) => string)}
	<ul class="m-0 list-none p-0">
		{#each ids as id (id)}
			<li>
				<Link
					class="text-foreground hover:bg-muted border-border/45 block border-b px-2.5 py-1.5 font-mono text-sm no-underline"
					href={href(id)}>{leafSegment(id)}</Link
				>
			</li>
		{/each}
	</ul>
{/snippet}
