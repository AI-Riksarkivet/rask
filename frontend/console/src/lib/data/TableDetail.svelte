<script lang="ts">
	import { resolve } from '$app/paths';
	// A table's page: its tabs, and the Settings menu that holds the writes. A write elsewhere on the page calls `load`,
	// which reads the page's one aggregate again.
	//
	// A section with an editor, a draft or a typed confirmation must sit under `{#key table}`, or it carries over when
	// the reader goes to another table.
	import { GrantsPanel } from '#lib/access/grants-panel/index.ts';
	import { Database, RefreshCw, ShieldAlert } from '@lucide/svelte';
	import * as Alert from '@ui-kit/core/alert';
	import { Badge } from '@ui-kit/core/badge';
	import * as Empty from '@ui-kit/core/empty';
	import { Spinner } from '@ui-kit/core/spinner';
	import { formatBytes } from '@ui-kit/core/utils';
	import { goto } from '$app/navigation';
	import { page } from '$app/state';
	import { warehouseOf } from '#lib/api/identifiers.ts';
	import { partErrored, type TableStats, type TableDetail, type TableTag } from './catalog';
	import { fetchTableDetail } from './remote/catalog.api';
	import { fetchWarehouse } from './remote/warehouses.api.ts';
	import CatalogName from './CatalogName.svelte';
	import ConnectSnippets from './ConnectSnippets.svelte';
	import DetailTabs from './DetailTabs.svelte';
	import TableHistory from './TableHistory.svelte';
	import TableLineage from './TableLineage.svelte';
	import ObjectLabels from './ObjectLabels.svelte';
	import TableContract from './TableContract.svelte';
	import TablePreview from './TablePreview.svelte';
	import BlobPreviewSection from './table-detail/BlobPreviewSection.svelte';
	import DeactivatedWarehouse from '#lib/pages/DeactivatedWarehouse.svelte';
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

	const TABS = ['overview', 'preview', 'versions', 'lineage', 'connect', 'access'];
	/** The catalog answers these metadata keys and refuses to have one written. */
	const RESERVED_PREFIX = 'rask.';
	// Read from the URL. Kept in state and written to the URL by an effect, a `?tab=` link can be lost on load.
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

	const detailRead = $derived(fetchTableDetail({ table }));
	const answer = $derived(detailRead.current);
	// A read that fails after a good one keeps the good one on screen. Not reactive: only the derived below writes it.
	let lastGood: { for: string; value: TableDetail } | null = null;
	const detail = $derived.by((): TableDetail | null => {
		if (answer?.ok) {
			lastGood = { for: table, value: answer.data };
			return answer.data;
		}
		return lastGood?.for === table ? lastGood.value : null;
	});
	const lastStatus = $derived(answer === undefined ? 0 : answer.ok ? 200 : answer.status);

	// The properties editor takes its values once, when it mounts, and its save writes every row. On a return to a table
	// the read first shows the answer kept from the last visit, so the editor waits for this visit's own answer: a save
	// from the old one would undo what others have written since.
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
	const warehouseRead = $derived(fetchWarehouse(warehouseOf(table)));
	/** Its record; the catalog refuses a table in a deactivated warehouse as it refuses a hidden one. */
	const warehouse = $derived(warehouseRead.current);
	// The breadcrumb of a missing table must link only the ancestors that exist.
	$effect(() => markMissing(scope, 'table', table, notInCatalog || denied));

	/** Reads the table again, or joins a read that is out or has just been answered. */
	async function load(): Promise<void> {
		await fetchTableDetail({ table });
	}

	/** Reads the table again in every case. */
	async function reread(): Promise<void> {
		await fetchTableDetail({ table }).refresh();
	}

	// Each part of the aggregate can fail alone. Its value is `null` then, or it would look like none, which invites
	// someone to write over what is there.
	const stats = $derived(
		partErrored(detail?.stats) ? null : ((detail?.stats ?? null) as TableStats | null),
	);
	const policies = $derived(partErrored(detail?.policy) ? null : (detail?.policy ?? null));
	const policy = $derived(policies?.own ?? null);
	const effectivePolicy = $derived(policies?.effective ?? null);
	const policyUnavailable = $derived(partErrored(detail?.policy));
	const schemaFields = $derived((detail?.describe.schema?.fields ?? []) as SchemaField[]);
	// The table's properties. The reserved keys are left out: a save that sent one back would be refused whole.
	const tableMeta = $derived(
		Object.fromEntries(
			Object.entries((detail?.describe.metadata ?? {}) as Record<string, string>).filter(
				([key]) => !key.startsWith(RESERVED_PREFIX),
			),
		),
	);
	const tableDescription = $derived((tableMeta.description ?? '').trim());
	const tags = $derived(
		partErrored(detail?.tags)
			? null
			: Object.entries((detail?.tags?.tags ?? {}) as Record<string, TableTag[1]>),
	);
	// `createAt` is in seconds, `manifestSize` in bytes.
	const branches = $derived(
		partErrored(detail?.branches)
			? null
			: Object.entries(
					(detail?.branches?.branches ?? {}) as Record<
						string,
						{ createAt?: number; manifestSize?: number | null }
					>,
				),
	);
	const indexes = $derived(
		partErrored(detail?.indexes)
			? null
			: ((detail?.indexes?.indexes ?? []) as {
					index_name?: string;
					columns?: string[];
					index_type?: string | null;
				}[]),
	);
</script>

<!-- The catalog answers a missing table and a hidden one alike, so the text says both. -->
{#snippet notVisible()}
	<Empty.Root size="sm" align="start" data-testid="table-not-visible">
		<Empty.Title
			>No table {table} that you can see: it does not exist, or you hold no grant on it.</Empty.Title
		>
	</Empty.Root>
{/snippet}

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
							{effectivePolicy}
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
	{:else if (notInCatalog || denied) && warehouse !== undefined}
		{#if warehouse.ok && warehouse.data.status === 'deactivated'}
			<DeactivatedWarehouse warehouse={warehouse.data.id} />
		{:else if notInCatalog}
			{#key table}
				<RecoverCard {table} onrecovered={load} absent={notVisible} />
			{/key}
		{:else}
			{@render notVisible()}
		{/if}
		<ExistingAncestors {scope} kind="table" id={table} />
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
				{#key table}
					<TablePreview {table} {tags} fields={schemaFields} />
				{/key}
			{:else if tab === 'versions'}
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

				{#key table}
					<TableHealth {table} {effectivePolicy} {policyUnavailable} />
					<ObjectLabels kind="table" id={table} />
					<TableContract {table} />
					<SchemaSection fields={schemaFields} />
					<BlobPreviewSection {table} fields={schemaFields} />
				{/key}
			{/if}
		</div>
	{/if}
</div>
