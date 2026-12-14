<script lang="ts">
	import { resolve } from '$app/paths';
	// `/tables/<id>` — the catalog table-detail view (#52): schema, stats, version + tag history, the
	// #50 maintenance policy (owner-gated set/delete), and its Access tab (every grant at the level it is held, and why). Data comes from the
	// `fetchTableDetail` query, which fans out the six catalog reads from the browser and answers them as
	// one aggregate; every write is a command carrying the signed-in user's bearer. A dataset the
	// catalog does not register renders the honest not-in-catalog state instead of a broken page.
	//
	// The page reads first (#901): the overview is the table's stats, its maintenance, labels, contract and schema,
	// read; every write is behind the one Settings menu in the header (`./table-detail/TableSettings`), whose
	// panels hold the sections that own each write. This file owns the ONE read (`load`), the derived part-splits,
	// the tab bar and the page states. The sections mount under `{#key table}`, so a navigation REMOUNTS them: every
	// editor, draft and armed confirm belongs to one table and resets by construction.
	import { GrantsPanel } from '#lib/access/grants-panel/index.ts';
	import { Database, RefreshCw, ShieldAlert } from '@lucide/svelte';
	import * as Alert from '@riksarkivet/ui/alert';
	import { Badge } from '@riksarkivet/ui/badge';
	import * as Empty from '@riksarkivet/ui/empty';
	import { Spinner } from '@riksarkivet/ui/spinner';
	import { formatBytes } from '@riksarkivet/ui/utils';
	import { goto } from '$app/navigation';
	import { page } from '$app/state';
	import type { Policy } from '#lib/policies.ts';
	import { partErrored, type TableStats, type TableDetail } from './catalog';
	import { fetchTableDetail } from './remote/catalog.api';
	import CatalogName from './CatalogName.svelte';
	import ConnectSnippets from './ConnectSnippets.svelte';
	import DetailTabs from './DetailTabs.svelte';
	import TableHistory from './TableHistory.svelte';
	import TableLineage from './TableLineage.svelte';
	import ObjectLabels from './ObjectLabels.svelte';
	import TableContract from './TableContract.svelte';
	import TablePreview from './TablePreview.svelte';
	import BlobPreviewSection from './table-detail/BlobPreviewSection.svelte';
	import ScopeCheck from '#lib/pages/ScopeCheck.svelte';
	import ExistingAncestors from '#lib/pages/ExistingAncestors.svelte';
	import { markMissing } from '#lib/pages/missing-object.svelte.ts';
	import type { Scope } from '#lib/scope.ts';
	import DeclaredTable from './table-detail/DeclaredTable.svelte';
	import RecoverCard from './table-detail/RecoverCard.svelte';
	import SchemaSection from './table-detail/SchemaSection.svelte';
	import TableHealth from './table-detail/TableHealth.svelte';
	import TableSettings from './table-detail/TableSettings.svelte';
	import type { SchemaField } from './table-detail/type-name';

	let { table, scope }: { table: string; scope: Scope } = $props();

	// The FGA view lives on an Access TAB (overview stays the default), and the overview carries the
	// table's labels and its data contract. Preview shows rows; Versions is the commit log with its tags and
	// branches; Lineage is what it was written from and what was written from it; Connect is how a
	// pipeline reaches the table.
	// `?tab=` deep-links a tab (the registry drawer's "access" jump uses it) and the tab bar now WRITES it,
	// so a tab is linkable, reload-stable and back-button-able.
	const TABS = ['overview', 'preview', 'versions', 'lineage', 'connect', 'access'];
	/** The platform's metadata keys: the catalog answers them and refuses a caller's write of one. */
	const RESERVED_PREFIX = 'rask.';
	// DERIVED from the URL, not mirrored into it: the tab is a linkable, reload-stable, back-button-able
	// piece of the address, and deriving it is the only way that cannot race. (Mirroring `tab` into the URL
	// from an effect left the deep link at the mercy of effect order — on reload the mirror stripped
	// `?tab=history` before the reader saw it, and the page opened on overview.)
	const tab = $derived.by(() => {
		const wanted = page.url.searchParams.get('tab') ?? 'overview';
		return TABS.includes(wanted) ? wanted : 'overview';
	});
	function selectTab(next: string): void {
		const url = new URL(page.url.href);
		if (next === 'overview') url.searchParams.delete('tab');
		else url.searchParams.set('tab', next);
		// eslint-disable-next-line svelte/no-navigation-without-resolve -- the current page's own URL with a new tab parameter
		goto(url, { replace: true, reset: false });
	}

	// The detail aggregate, held through the read layer: one instance per table, so a navigation reads
	// the new table's instance (no latest-wins guard to hand-write) and a write's `load()` re-reads it.
	const detailRead = $derived(fetchTableDetail({ table }));
	const answer = $derived(detailRead.current);
	// A failed re-read after a write keeps the last good detail on screen, as a refused write does: the
	// page only falls back to its failure states while no answer for this table has ever been good. The
	// memo is a plain (non-reactive) cache the derivation alone writes.
	let lastGood: { for: string; value: TableDetail } | null = null;
	const detail = $derived.by((): TableDetail | null => {
		if (answer?.ok) {
			lastGood = { for: table, value: answer.data };
			return answer.data;
		}
		return lastGood?.for === table ? lastGood.value : null;
	});
	const lastStatus = $derived(answer === undefined ? 0 : answer.ok ? 200 : answer.status);

	// The properties editor seeds once from what it mounts with, and its save upserts every row. On a
	// return to a table the read layer paints the answer kept from the earlier visit while it re-reads,
	// so the editor mounts only once this visit has read the table good: seeded from a kept answer, its
	// save would write back a value the catalog has since changed. Once mounted it stays for the visit,
	// so a re-read after its own save neither reseeds it nor unmounts it on a failure. The memo is a
	// plain cache the derivation alone writes, keyed by the visit.
	const detailVisit = $derived(detailRead.visit());
	let readThisVisit: object | null = null;
	const propertiesReady = $derived.by((): boolean => {
		if (detailVisit.current?.ok) readThisVisit = detailVisit;
		return readThisVisit === detailVisit;
	});

	const unauthorized = $derived(detail === null && lastStatus === 401);
	const notInCatalog = $derived(detail === null && lastStatus === 404);
	const denied = $derived(detail === null && lastStatus === 403);
	const offline = $derived(detail === null && ![0, 200, 401, 403, 404].includes(lastStatus));
	// While the table is missing or hidden, the shell's breadcrumb links only the ancestors that exist, as the page does.
	$effect(() => markMissing(scope, 'table', table, notInCatalog || denied));

	/** Read the detail again (a write changed it): the call re-reads unless a read is already out. */
	async function load(): Promise<void> {
		await fetchTableDetail({ table });
	}

	/** Read the detail again past the read cache: the first write made it a different table. */
	async function reread(): Promise<void> {
		await fetchTableDetail({ table }).refresh();
	}

	// Split each part into "resolved value" vs "upstream failed" so the markup can render an honest
	// "unavailable" instead of an affirmative empty state (which for policy would invite an overwrite).
	const stats = $derived(
		partErrored(detail?.stats) ? null : ((detail?.stats ?? null) as TableStats | null),
	);
	const policy = $derived(
		partErrored(detail?.policy) ? null : ((detail?.policy ?? null) as Policy | null),
	);
	const policyUnavailable = $derived(partErrored(detail?.policy));
	const schemaFields = $derived((detail?.describe.schema?.fields ?? []) as SchemaField[]);
	// #74 tail — the table's schema-level metadata map (what schema_metadata/update sets), for the properties
	// editor. `describe.metadata` is the current map; absent → an empty, still-editable map. The catalog answers the
	// table's file format beside it under its reserved `rask.` keys, which no caller writes ([[LH-260]]): they are not
	// the user's properties, and a save that sent one back would be refused whole.
	const tableMeta = $derived(
		Object.fromEntries(
			Object.entries((detail?.describe.metadata ?? {}) as Record<string, string>).filter(
				([key]) => !key.startsWith(RESERVED_PREFIX),
			),
		),
	);
	// #78 — `description` is the reserved property: the table's own prose. Rendered here READ-ONLY, under
	// the name; editing it stays in the Properties section, so there is one editor and one door.
	const tableDescription = $derived((tableMeta.description ?? '').trim());
	const tags = $derived(
		partErrored(detail?.tags)
			? []
			: Object.entries(
					(detail?.tags?.tags ?? {}) as Record<
						string,
						{ version?: number; branch?: string | null }
					>,
				),
	);
	// Lance branches: a name → BranchContents map (createAt in seconds, manifestSize in bytes).
	const branches = $derived(
		partErrored(detail?.branches)
			? []
			: Object.entries(
					(detail?.branches?.branches ?? {}) as Record<
						string,
						{ createAt?: number; manifestSize?: number | null }
					>,
				),
	);
	// Indexes on the table (#64) — scalar/vector, each over one or more columns.
	const indexes = $derived(
		partErrored(detail?.indexes)
			? []
			: ((detail?.indexes?.indexes ?? []) as {
					index_name?: string;
					columns?: string[];
					index_type?: string | null;
				}[]),
	);
</script>

<ScopeCheck {scope} kind="table" id={table} />
<div class="flex w-full min-w-0 flex-col gap-6 px-6 py-6 md:px-8">
	<header class="flex flex-col gap-1.5">
		<div class="flex flex-wrap items-center gap-2.5">
			<Database aria-hidden="true" class="text-muted-foreground size-4" />
			<CatalogName id={table} kind="table" />
			{#if detail?.describe.version != null}
				<Badge variant="secondary" class="font-mono normal-case">v{detail.describe.version}</Badge>
			{/if}
			{#if detail !== null && !detail.declared}
				<div class="ml-auto">
					{#key table}
						<TableSettings
							{table}
							{scope}
							fields={schemaFields}
							{tableMeta}
							{propertiesReady}
							{indexes}
							{policy}
							{policyUnavailable}
							onchanged={load}
						/>
					{/key}
				</div>
			{/if}
		</div>
		{#if tableDescription}
			<p
				class="text-muted-foreground max-w-[78ch] text-sm whitespace-pre-wrap"
				data-testid="table-description"
			>
				{tableDescription}
			</p>
		{/if}
	</header>

	{#if unauthorized}
		<Alert.Root variant="warning">
			<ShieldAlert aria-hidden="true" />
			<Alert.Title>
				This catalog needs you signed in: <a
					class="underline"
					href={resolve(`auth/login?redirect=${encodeURIComponent(page.url.pathname)}`)}>sign in</a
				> to see the table.
			</Alert.Title>
		</Alert.Root>
	{:else if notInCatalog}
		<!-- #75: a 404 here is exactly where someone lands right after dropping a table, so this is
		     where recovery belongs. RecoverCard asks the catalog's trash for a record and renders the
		     recover offer or the honest not-registered copy itself; keyed so a navigation between two
		     404s cannot carry one table's record (or a failed undrop's error) onto the next. -->
		{#key table}
			<RecoverCard {table} onrecovered={load} />
		{/key}
		<ExistingAncestors {scope} kind="table" id={table} />
	{:else if denied}
		<!-- A 403 is the catalog keeping existence to itself: it does not say the table exists. -->
		<Empty.Root size="sm" align="start" data-testid="table-not-visible">
			<Empty.Title
				>No table {table} that you can see: it does not exist, or you hold no grant on it.</Empty.Title
			>
			<Empty.Content><ExistingAncestors {scope} kind="table" id={table} /></Empty.Content>
		</Empty.Root>
	{:else if offline}
		<Alert.Root variant="destructive">
			<RefreshCw aria-hidden="true" />
			<Alert.Title>The catalog could not be reached (HTTP {lastStatus}).</Alert.Title>
		</Alert.Root>
	{:else if detail === null}
		<Spinner label="Reading the table…" showLabel />
	{:else if detail.declared}
		{#key table}
			<DeclaredTable {table} onwritten={reread} />
		{/key}
	{:else}
		<div class="flex flex-col gap-4">
			<DetailTabs tabs={TABS} active={tab} onselect={selectTab} />
			{#if tab === 'preview'}
				<!-- Keyed by table: a navigation remounts the preview, so its typed limit and rows reset. -->
				{#key table}
					<TablePreview {table} />
				{/key}
			{:else if tab === 'versions'}
				<!-- #113 the commit log. Keyed by table so a navigation REMOUNTS it: every selection, armed
				     confirm and filter belongs to one table and resets by construction. -->
				{#key table}
					<TableHistory
						{table}
						{tags}
						{branches}
						currentVersion={detail.describe.version ?? null}
						onchange={load}
					/>
				{/key}
			{:else if tab === 'lineage'}
				<!-- Keyed by table: a navigation to a table the graph links remounts it, so its depth resets. -->
				{#key table}
					<TableLineage {table} />
				{/key}
			{:else if tab === 'connect'}
				<ConnectSnippets id={table} kind="table" />
			{:else if tab === 'access'}
				<section aria-labelledby="access-heading" class="flex flex-col gap-2">
					<h2
						id="access-heading"
						class="text-muted-foreground text-[0.6875rem] tracking-[0.07em] uppercase"
					>
						Access
					</h2>
					{#key table}
						<GrantsPanel kind="table" id={table} />
					{/key}
				</section>
			{:else}
				<section aria-labelledby="stats-heading" class="flex flex-col gap-2">
					<h2
						id="stats-heading"
						class="text-muted-foreground text-[0.6875rem] tracking-[0.07em] uppercase"
					>
						Stats
					</h2>
					{#if partErrored(detail.stats)}
						<p class="text-muted-foreground text-[0.8125rem]">
							The stats could not be read right now.
						</p>
					{:else}
						<dl class="flex flex-wrap gap-x-8 gap-y-2 text-sm" data-testid="table-stats">
							<div class="flex flex-col">
								<dt class="text-muted-foreground text-[0.8125rem]">Rows</dt>
								<dd class="font-mono">{stats?.num_rows ?? '—'}</dd>
							</div>
							<div class="flex flex-col">
								<dt class="text-muted-foreground text-[0.8125rem]">Size</dt>
								<dd class="font-mono">{formatBytes(stats?.total_bytes)}</dd>
							</div>
							<div class="flex flex-col">
								<dt class="text-muted-foreground text-[0.8125rem]">Indexes</dt>
								<dd class="font-mono">{stats?.num_indices ?? 0}</dd>
							</div>
							<!-- #78 the catalog's fixed file format (Lance columnar, storage 2.2) — never a silent guess. -->
							{#if detail.format}
								<div class="flex flex-col">
									<dt class="text-muted-foreground text-[0.8125rem]">Format</dt>
									<dd>{detail.format.name}, storage version {detail.format.storage_version}</dd>
								</div>
							{/if}
							{#if detail.describe.location}
								<div class="flex min-w-0 flex-col">
									<dt class="text-muted-foreground text-[0.8125rem]">Location</dt>
									<dd class="font-mono text-[0.8125rem] [overflow-wrap:anywhere]">
										{detail.describe.location}
									</dd>
								</div>
							{/if}
						</dl>
					{/if}
				</section>

				<!-- The sections own their state; `{#key table}` is what resets it on navigation. -->
				{#key table}
					<TableHealth {table} {policy} {policyUnavailable} />
					<ObjectLabels kind="table" id={table} />
					<TableContract {table} />
					<SchemaSection fields={schemaFields} />
					<BlobPreviewSection {table} fields={schemaFields} />
				{/key}
			{/if}
		</div>
	{/if}
</div>
