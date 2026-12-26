<script lang="ts">
	import { resolve } from '$app/paths';
	// A table's page: its tabs, and the Settings menu that holds the writes. A write elsewhere on the page calls `load`,
	// which reads the page's one aggregate again.
	//
	// A section with an editor, a draft or a typed confirmation must sit under `{#key table}`, or it carries over when
	// the reader goes to another table.
	import ObjectAccess from '#lib/access/ObjectAccess.svelte';
	import { LayoutDashboard, ShieldAlert } from '@lucide/svelte';
	import * as Alert from '@ui-kit/core/alert';
	import { Badge } from '@ui-kit/core/badge';
	import { Button } from '@ui-kit/core/button';
	import * as Empty from '@ui-kit/core/empty';
	import { Spinner } from '@ui-kit/core/spinner';
	import { formatBytes } from '@ui-kit/core/utils';
	import { page } from '$app/state';
	import { warehouseOf } from '#lib/api/identifiers.ts';
	import { partErrored, sizeInWords, type TableStats, type TableDetail } from './catalog';
	import { fetchTableDetail } from './remote/catalog.api';
	import { fetchWarehouse } from './remote/warehouses.api.ts';
	import ObjectHead from './ObjectHead.svelte';
	import ConnectSnippets from './ConnectSnippets.svelte';
	import { addressTab } from './address-tab.svelte.ts';
	import DetailTabs from './DetailTabs.svelte';
	import LastWritten from './LastWritten.svelte';
	import TableLineage from './TableLineage.svelte';
	import TableVersions from './TableVersions.svelte';
	import ObjectLabels from './ObjectLabels.svelte';
	import TableContract from './TableContract.svelte';
	import TablePreview from './TablePreview.svelte';
	import DeactivatedWarehouse from '#lib/pages/DeactivatedWarehouse.svelte';
	import ScopeCheck from '#lib/pages/ScopeCheck.svelte';
	import ExistingAncestors from '#lib/pages/ExistingAncestors.svelte';
	import { markMissing } from '#lib/pages/missing-object.svelte.ts';
	import { catalogPath } from '#lib/catalog-trail.ts';
	import { workbenchHref, type Scope } from '#lib/scope.ts';
	import DeclaredTable from './table-detail/DeclaredTable.svelte';
	import InTheTrash from './table-detail/InTheTrash.svelte';
	import SchemaSection from './table-detail/SchemaSection.svelte';
	import TableHealth from './table-detail/TableHealth.svelte';
	import TableSettings from './table-detail/TableSettings.svelte';
	import { branchesIn, tagsIn } from './table-parts.ts';
	import { classifiedColumns, type SchemaField } from './table-detail/type-name';
	import Fact from '#lib/Fact.svelte';
	import { figure } from '#lib/plural.ts';
	import ReadFailed from '#lib/ReadFailed.svelte';

	let { table, scope }: { table: string; scope: Scope } = $props();

	const TABS = ['overview', 'preview', 'versions', 'lineage', 'connect', 'access'] as const;
	/** The catalog answers these metadata keys and refuses to have one written. */
	const RESERVED_PREFIX = 'rask.';
	/** Those of a table that has no version yet. */
	const DECLARED_TABS = ['overview', 'connect', 'access'] as const;
	const address = addressTab(TABS);
	const tab = $derived(address.active);

	const detailRead = $derived(fetchTableDetail({ table }));
	const answer = $derived(detailRead.current);
	const detail = $derived(answer?.ok ? answer.data : null);

	// The properties editor takes its values once, when it mounts, and its save writes every row. On a return to a table
	// the read first shows the answer kept from the last visit, so the editor waits for this visit's own answer: a save
	// from the old one would undo what others have written since.
	const detailVisit = $derived(detailRead.visit());
	const propertiesReady = $derived(detailVisit.current?.ok === true);

	const failure = $derived(answer?.ok === false ? answer : null);
	const unauthorized = $derived(failure?.status === 401);
	const notInCatalog = $derived(failure?.status === 404);
	const denied = $derived(failure?.status === 403);
	const warehouseRead = $derived(fetchWarehouse(warehouseOf(table)));
	/** Its record; the catalog refuses a table in a deactivated warehouse as it refuses a hidden one. */
	const warehouse = $derived(warehouseRead.current);
	// The breadcrumb of a missing table must link only the ancestors that exist.
	$effect(() => markMissing(scope, 'table', table, notInCatalog || denied));

	/** Reads the table again. A call of the read alone would join one that began before the write it follows. */
	async function load(): Promise<void> {
		await detailRead.refresh();
	}

	// Each part of the aggregate can fail alone. Its value is `null` then, or it would look like none, which invites
	// someone to write over what is there.
	const stats = $derived(
		partErrored(detail?.stats) ? null : ((detail?.stats ?? null) as TableStats | null),
	);
	const size = $derived(detail === null || partErrored(detail.size) ? null : (detail.size ?? null));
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
	const tags = $derived(tagsIn(detail));
	const branches = $derived(branchesIn(detail));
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
			>No table {catalogPath(table)} that you can see: it does not exist, or you hold no grant on it.</Empty.Title
		>
	</Empty.Root>
{/snippet}

{#snippet access()}
	<section aria-labelledby="access-heading" class="flex flex-col gap-2">
		<h2 id="access-heading" class="text-base">Access</h2>
		{#key table}
			<ObjectAccess kind="table" id={table} />
		{/key}
	</section>
{/snippet}

<ScopeCheck {scope} kind="table" id={table} />
<div class="flex w-full min-w-0 flex-col gap-6 px-6 py-6">
	<header class="flex flex-col gap-1.5">
		<ObjectHead id={table} kind="table">
			{#snippet beside()}
				{#if detail?.describe.version != null}
					<Badge variant="secondary">v{detail.describe.version}</Badge>
				{/if}
			{/snippet}
			{#snippet actions()}
				{#if detail !== null && !detail.declared}
					<Button variant="ghost" size="sm" href={workbenchHref(table)}>
						<LayoutDashboard aria-hidden="true" /> Open in the Workbench
					</Button>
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
				{/if}
			{/snippet}
		</ObjectHead>
		{#if tableDescription}
			<p
				class="text-muted-foreground max-w-[78ch] text-sm whitespace-pre-wrap"
				data-testid="table-description"
			>
				{tableDescription}
			</p>
		{/if}
		{#if detail !== null && !detail.declared}
			<LastWritten written={detail.lastWrite} />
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
				<InTheTrash
					{table}
					onrestored={() => detailRead.catch(() => undefined)}
					absent={notVisible}
				/>
			{/key}
		{:else}
			{@render notVisible()}
		{/if}
		<ExistingAncestors {scope} kind="table" id={table} />
	{:else if failure && !notInCatalog && !denied}
		<ReadFailed what="The table" {failure} onretry={() => void load()} />
	{:else if detail === null}
		<Spinner label="Reading the table…" showLabel />
	{:else if detail.declared}
		{@const active = DECLARED_TABS.find((known) => known === tab) ?? DECLARED_TABS[0]}
		<div class="flex flex-col gap-4">
			<DetailTabs tabs={[...DECLARED_TABS]} {active} onselect={address.select} />
			<!-- Hidden on the other tabs, so that rows being typed are kept. -->
			<div hidden={active !== 'overview'}>
				{#key table}
					<DeclaredTable {table} onwritten={load} />
				{/key}
			</div>
			{#if active === 'connect'}
				<ConnectSnippets id={table} kind="table" />
			{:else if active === 'access'}
				{@render access()}
			{/if}
		</div>
	{:else}
		<div class="flex flex-col gap-4">
			<DetailTabs tabs={[...TABS]} active={tab} onselect={address.select} />
			{#if tab === 'preview'}
				{#key table}
					<TablePreview
						{table}
						latest={detail.describe.version ?? null}
						{tags}
						fields={schemaFields}
					/>
				{/key}
			{:else if tab === 'versions'}
				{#key table}
					<TableVersions
						{table}
						{tags}
						{branches}
						currentVersion={detail.describe.version ?? null}
						{effectivePolicy}
						onreload={load}
					/>
				{/key}
			{:else if tab === 'lineage'}
				{#key table}
					<TableLineage {table} lastWrite={detail.lastWrite} />
				{/key}
			{:else if tab === 'connect'}
				<ConnectSnippets id={table} kind="table" classified={classifiedColumns(schemaFields)} />
			{:else if tab === 'access'}
				{@render access()}
			{:else}
				<div class="flex flex-col gap-7">
					<section aria-labelledby="stats-heading" class="flex flex-col gap-2">
						<h2 id="stats-heading" class="text-base">Stats</h2>
						{#if partErrored(detail.stats)}
							<p class="text-muted-foreground text-sm">The stats could not be read right now.</p>
						{:else}
							<dl class="flex flex-wrap gap-x-8 gap-y-2 text-sm" data-testid="table-stats">
								<Fact name="Rows">{stats?.num_rows == null ? '—' : figure(stats.num_rows)}</Fact>
								<Fact name="Size"
									>{size === null ? '—' : sizeInWords(size)}{#if size !== null && size.blob_bytes > 0}, of
										which {formatBytes(size.blob_bytes)} in files{/if}</Fact
								>
								<Fact name="Indexes">{stats?.num_indices ?? 0}</Fact>
								{#if detail.format}
									<Fact name="Format"
										>{detail.format.name}, storage version {detail.format.storage_version}</Fact
									>
								{/if}
								{#if detail.describe.location}
									<Fact name="Location" code>{detail.describe.location}</Fact>
								{/if}
							</dl>
						{/if}
					</section>

					{#key table}
						<SchemaSection fields={schemaFields} />
						<TableHealth {table} {effectivePolicy} {policyUnavailable} />
						<ObjectLabels kind="table" id={table} />
						<TableContract {table} />
					{/key}
				</div>
			{/if}
		</div>
	{/if}
</div>
