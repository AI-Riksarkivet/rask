<script lang="ts">
	import { resolve } from '$app/paths';
	// `/tables/<id>` — the catalog table-detail view (#52): schema, stats, version + tag history, the
	// #50 maintenance policy (owner-gated set/delete), and the #51 access review. Data comes from the
	// `fetchTableDetail` query, which fans out the six catalog reads from the browser and answers them as
	// one aggregate; every write is a command carrying the signed-in user's bearer. A dataset the
	// catalog does not register renders the honest not-in-catalog state instead of a broken page.
	//
	// #98 SPLIT: each admin workflow lives in `./table-detail/` as its own component owning its own
	// state (SchemaSection, InsertRowsSection, RowOpsSection, BlobPreviewSection, IndexesSection,
	// MaintenanceSection, DangerZone, RecoverCard). This file owns the ONE read (`load`), the derived
	// part-splits, the tab bar and the page states. The workflow sections mount under `{#key table}`
	// (the TableHistory precedent), so a navigation REMOUNTS them: every editor, draft and armed
	// confirm belongs to one table and resets by construction, with no hand-written reset.
	import { GrantsPanel, type GrantsClient } from '#lib/access/grants-panel/index.ts';
	import { Database, RefreshCw, ShieldAlert } from '@lucide/svelte';
	import { Button } from '@riksarkivet/ui/button';
	import { goto } from '$app/navigation';
	import { page } from '$app/state';
	import AccessGraph from './AccessGraph.svelte';
	import {
		checkAccess,
		fetchAccess,
		fetchMyPermissions,
		grantAccess,
		revokeAccess,
	} from './remote/access-objects.api';
	import type { Policy } from '#lib/policies.ts';
	import { partErrored, type TableStats, type TableDetail } from './catalog';
	import { fetchTableDetail } from './remote/catalog.api';
	import CatalogName from './CatalogName.svelte';
	import ConnectSnippets from './ConnectSnippets.svelte';
	import DetailTabs from './DetailTabs.svelte';
	import { fmtBytes } from './history';
	import TableHistory from './TableHistory.svelte';
	import TableLineage from './TableLineage.svelte';
	import ObjectLabels from './ObjectLabels.svelte';
	import TableContract from './TableContract.svelte';
	import TablePreview from './TablePreview.svelte';
	import TableProperties from './TableProperties.svelte';
	import BlobPreviewSection from './table-detail/BlobPreviewSection.svelte';
	import DangerZone from './table-detail/DangerZone.svelte';
	import DeclaredTable from './table-detail/DeclaredTable.svelte';
	import IndexesSection from './table-detail/IndexesSection.svelte';
	import InsertRowsSection from './table-detail/InsertRowsSection.svelte';
	import MaintenanceSection from './table-detail/MaintenanceSection.svelte';
	import RecoverCard from './table-detail/RecoverCard.svelte';
	import RowOpsSection from './table-detail/RowOpsSection.svelte';
	import SchemaSection from './table-detail/SchemaSection.svelte';
	import type { SchemaField } from './table-detail/type-name';

	let { table }: { table: string } = $props();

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

	// The catalog calls the grants panel makes, bound to this page's reads and writes: the panel's
	// positional signature onto the data functions' single argument.
	const grantsClient: GrantsClient = {
		fetchAccess: (kind, id) => fetchAccess({ kind, id }),
		checkAccess: (kind, id, user, relation) => checkAccess({ kind, id, user, relation }),
		grantAccess: (kind, id, user, relation) => grantAccess({ kind, id, user, relation }),
		revokeAccess: (kind, id, user, relation) => revokeAccess({ kind, id, user, relation }),
		// #143: the panel renders a refused Grant/Revoke DISABLED WITH ITS REASON rather than letting
		// the user discover the denial from a 403. It needs the caller's own verdicts to do that, and
		// the console owns the transport — so the seam gains a fifth member like the four above.
		fetchMyPermissions: (kind, id) => fetchMyPermissions({ kind, id }),
	};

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

	// #81 the SvelteFlow authorization graph is lazy-mounted (heavy) behind this toggle, open only for
	// the table it was opened on, so a navigation closes it by derivation.
	let graphFor = $state<string | null>(null);
	const showGraph = $derived(graphFor === table);

	const unauthorized = $derived(detail === null && lastStatus === 401);
	const notInCatalog = $derived(detail === null && lastStatus === 404);
	const denied = $derived(detail === null && lastStatus === 403);
	const offline = $derived(detail === null && ![0, 200, 401, 403, 404].includes(lastStatus));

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
	const versions = $derived(
		partErrored(detail?.versions)
			? []
			: ((detail?.versions?.versions ?? []) as {
					version?: number;
					timestamp_millis?: number | null;
					manifest_size?: number | null;
					e_tag?: string | null;
				}[]),
	);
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

<div class="page">
	<header>
		<Database size={16} />
		<CatalogName id={table} kind="table" />
		{#if detail?.describe.version != null}
			<span class="sub mono">v{detail.describe.version}</span>
		{/if}
	</header>
	{#if tableDescription}
		<p class="tdesc">{tableDescription}</p>
	{/if}

	{#if unauthorized}
		<div class="empty">
			<ShieldAlert size={16} />
			<p>
				This stack is governed — <a
					href={resolve(`auth/login?redirect=${encodeURIComponent(page.url.pathname)}`)}>sign in</a
				> to view table details.
			</p>
		</div>
	{:else if notInCatalog}
		<!-- #75: a 404 here is exactly where someone lands right after dropping a table, so this is
		     where recovery belongs. RecoverCard asks the catalog's trash for a record and renders the
		     recover offer or the honest not-registered copy itself; keyed so a navigation between two
		     404s cannot carry one table's record (or a failed undrop's error) onto the next. -->
		{#key table}
			<RecoverCard {table} onrecovered={load} />
		{/key}
	{:else if denied}
		<!-- A 403 is the catalog keeping existence to itself: it does not say the table exists. -->
		<div class="empty" data-testid="table-not-visible">
			<p>No table {table} that you can see: it does not exist, or you hold no grant on it.</p>
		</div>
	{:else if offline}
		<div class="empty">
			<RefreshCw size={16} />
			<p>Catalog unreachable (HTTP {lastStatus}).</p>
		</div>
	{:else if detail === null}
		<div class="empty"><p>Loading…</p></div>
	{:else if detail.declared}
		{#key table}
			<DeclaredTable {table} onwritten={reread} />
		{/key}
	{:else}
		<!-- Goal cond 3: overview (default) | preview (goal cond 5) | history (#113) | access. -->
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
					manifests={versions}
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
			<section>
				<h2>Access</h2>
				<GrantsPanel dataset={table} client={grantsClient} />
				<!-- #81 the relationship graph is heavy (SvelteFlow) — lazy-mount behind a toggle. -->
				<Button
					variant="ghost"
					size="sm"
					class="mt-2.5 mb-2"
					onclick={() => (graphFor = showGraph ? null : table)}
				>
					{showGraph ? 'Hide' : 'Show'} authorization graph
				</Button>
				{#if showGraph}<AccessGraph dataset={table} />{/if}
			</section>
		{/if}
		<!-- The overview is HIDDEN on the other tabs, not unmounted — the original kept every section's
		     state in the always-mounted parent, so a typed draft, an armed confirm or an unread result
		     message survived an overview → history → overview round trip. The split moved that state
		     into the children, so an {#if} here would destroy it on every tab flip (caught by the #98
		     adversarial review); `hidden` keeps the instances (and their state) alive while `{#key
		     table}` below still resets them on a table NAVIGATION, which is the one reset that is
		     wanted. -->
		<div hidden={tab !== 'overview'}>
			<section>
				<h2>Stats</h2>
				{#if partErrored(detail.stats)}
					<p class="mut">Stats unavailable right now.</p>
				{:else}
					<div class="stats mono">
						<span>{stats?.num_rows ?? '—'} rows</span>
						<span>{fmtBytes(stats?.total_bytes)}</span>
						<span>{stats?.num_indices ?? 0} indices</span>
						<!-- #78 the catalog's fixed file format (Lance columnar, storage 2.2) — never a silent guess. -->
						{#if detail.format}
							<span
								class="fmt"
								title="This catalog stores Lance only; format-selecting properties are rejected."
								>{detail.format.name} · storage v{detail.format.storage_version}</span
							>
						{/if}
						{#if detail.describe.location}<span class="loc">{detail.describe.location}</span>{/if}
					</div>
				{/if}
			</section>

			<!-- The workflow sections own their state; `{#key table}` is what resets it on navigation
			     (see the header comment). Keep any new section INSIDE this block for the same reason. -->
			{#key table}
				<ObjectLabels kind="table" id={table} />
				<TableContract {table} />
				<SchemaSection {table} fields={schemaFields} onchanged={load} />

				<!-- #74 tail — table + per-column property editor (writer-gated by the catalog, on the signed-in user's bearer). -->
				{#if propertiesReady}
					<TableProperties {table} fields={schemaFields} {tableMeta} onchange={load} />
				{:else}
					<section>
						<h2>Properties</h2>
						{#if detailVisit.settled}
							<p class="mut" data-testid="properties-unread">
								This table could not be read again, so its properties are not shown: an editor
								filled from an earlier answer could write old values back. Reload to try again.
							</p>
						{:else}
							<p class="mut">Reading this table's properties…</p>
						{/if}
					</section>
				{/if}

				<InsertRowsSection {table} onchanged={load} />
				<RowOpsSection {table} onchanged={load} />
				<BlobPreviewSection {table} fields={schemaFields} />
				<IndexesSection {table} {indexes} onchanged={load} />
				<MaintenanceSection {table} {policy} {policyUnavailable} onchanged={load} />
				<DangerZone {table} />
			{/key}
		</div>
	{/if}
</div>

<style>
	.page {
		max-width: 860px;
		margin: 0 auto;
		padding: 56px 20px 40px;
	}
	header {
		display: flex;
		align-items: baseline;
		gap: 10px;
		margin-bottom: 18px;
	}
	/* The description belongs TO the name, so it closes the gap under it rather than opening a second one. */
	header:has(+ .tdesc) {
		margin-bottom: 6px;
	}
	.tdesc {
		margin: 0 0 18px;
		max-width: 78ch;
		color: var(--muted-foreground);
		font-size: 13px;
		line-height: 1.5;
		white-space: pre-wrap;
	}
	h2 {
		font-size: 13px;
		text-transform: uppercase;
		letter-spacing: 0.06em;
		color: var(--muted-foreground);
		margin: 0 0 8px;
	}
	section {
		margin-bottom: 22px;
	}
	.sub {
		color: var(--muted-foreground);
		font-size: 12px;
	}
	.stats {
		display: flex;
		flex-wrap: wrap;
		gap: 14px;
		font-size: 12px;
		color: var(--muted-foreground);
	}
	.loc {
		color: var(--muted-foreground);
	}
	.fmt {
		border: 1px solid color-mix(in srgb, var(--accent, #ffc14d) 45%, var(--border));
		border-radius: var(--radius-sm);
		padding: 0 6px;
		color: var(--muted-foreground);
	}
	.mut {
		color: var(--muted-foreground);
		font-size: 12px;
	}
	.empty {
		display: flex;
		align-items: center;
		gap: 8px;
		color: var(--muted-foreground);
		padding: 32px 0;
	}
</style>
