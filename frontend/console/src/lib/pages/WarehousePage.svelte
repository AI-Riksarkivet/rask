<script lang="ts">
	// A warehouse's page. `scope` is its project, or null for the estate's own warehouse, which has no record.
	import Link from '#lib/Link.svelte';
	import * as Alert from '@ui-kit/core/alert';
	import { Badge } from '@ui-kit/core/badge';
	import * as Empty from '@ui-kit/core/empty';
	import { Spinner } from '@ui-kit/core/spinner';
	import { resolve } from '$app/paths';
	import { page } from '$app/state';
	import { fetchTables } from '#lib/data/remote/catalog.api.ts';
	import {
		fetchEstateWarehouses,
		fetchWarehouse,
		fetchWarehouseNamespaces,
	} from '#lib/data/remote/warehouses.api.ts';
	import { daysInWords } from '#lib/data/trash.ts';
	import DeclaredInGit, { declaredInGit } from '#lib/data/DeclaredInGit.svelte';
	import Trash from '#lib/data/Trash.svelte';
	import { addressTab } from '#lib/data/address-tab.svelte.ts';
	import ConnectSnippets from '#lib/data/ConnectSnippets.svelte';
	import DetailTabs from '#lib/data/DetailTabs.svelte';
	import NamespaceCounts from '#lib/data/NamespaceCounts.svelte';
	import WarehouseSettings from '#lib/data/WarehouseSettings.svelte';
	import Moment from '#lib/Moment.svelte';
	import ObjectAccess from '#lib/access/ObjectAccess.svelte';
	import { projectHref, type Scope } from '#lib/scope.ts';
	import DeactivatedWarehouse from './DeactivatedWarehouse.svelte';
	import ScopeCheck from './ScopeCheck.svelte';
	import ExistingAncestors from './ExistingAncestors.svelte';
	import { markMissing } from './missing-object.svelte.ts';
	import NothingHere from '#lib/NothingHere.svelte';
	import ReadFailed from '#lib/ReadFailed.svelte';
	import Fact from '#lib/Fact.svelte';
	import { capitalised } from '#lib/capitalised.ts';
	import PageHead from '#lib/PageHead.svelte';
	import { KIND_ICONS } from '#lib/kind-icons.ts';

	let { scope, id }: { scope: Scope; id: string } = $props();

	const TABS = ['overview', 'connect', 'access'] as const;
	const address = addressTab(TABS);
	const tab = $derived(address.active);

	const reads = $derived({
		wh: fetchWarehouse(id),
		ns: fetchWarehouseNamespaces(id),
		tables: fetchTables({ warehouse: id }),
	});
	const whRes = $derived(reads.wh.current);
	const nsRes = $derived(reads.ns.current);
	const tRes = $derived(reads.tables.current);
	const settled = $derived(whRes !== undefined && nsRes !== undefined && tRes !== undefined);

	const wh = $derived(settled && whRes?.ok ? whRes.data : null);
	const failure = $derived(settled && whRes?.ok === false ? whRes : null);

	const tables = $derived(settled && tRes?.ok ? tRes.data.tables.map((t) => t.name) : null);
	// A missing record alone does not tell the estate's own warehouse from one that is not there.
	const ownRead = $derived(whRes?.ok === false ? fetchEstateWarehouses() : null);
	const own = $derived(ownRead?.current);
	const estate = $derived(settled && own?.ok === true && own.data.includes(id));

	const unauthorized = $derived(failure?.status === 401);
	const denied = $derived(failure?.status === 403);
	const missing = $derived(failure?.status === 404 && own !== undefined && !estate);
	const failedRead = $derived(
		failure !== null && ![401, 403, 404].includes(failure.status) ? failure : null,
	);

	function load(): void {
		for (const read of Object.values(reads)) void read.refresh();
	}

	const namespaces = $derived(nsRes?.ok ? nsRes.data.namespaces : []);

	const deactivated = $derived(wh?.status === 'deactivated');
	$effect(() => markMissing(scope, 'warehouse', id, denied || missing));
</script>

{#snippet signedOut(what: string)}
	<Alert.Root variant="warning" size="sm" class="text-sm">
		<Alert.Title>
			You are signed out. <a
				class="underline"
				href={resolve(`auth/login?redirect=${encodeURIComponent(page.url.pathname)}`)}>Sign in</a
			>
			to see {what}.
		</Alert.Title>
	</Alert.Root>
{/snippet}

{#snippet namespaceList()}
	<section class="mb-7">
		<h2 class="mb-2 text-base">Namespaces</h2>
		{#if nsRes?.ok === false}
			<ReadFailed what="The namespaces" failure={nsRes} onretry={() => void reads.ns.refresh()} />
		{:else if namespaces.length === 0}
			<NothingHere>No namespaces in this warehouse that you can see.</NothingHere>
		{:else}
			<p class="text-muted-foreground mb-2 max-w-[78ch] text-sm">
				Those directly in this warehouse. Each counts the tables that you can see in it and in the
				namespaces beneath it.
			</p>
			<NamespaceCounts {scope} {namespaces} {tables} label="Namespaces in this warehouse" />
		{/if}
	</section>
{/snippet}

<svelte:head><title>{id} · warehouses · rask</title></svelte:head>
<ScopeCheck {scope} kind="warehouse" {id} />

<div class="min-w-0 px-6 py-6">
	<PageHead class="mb-4" icon={KIND_ICONS.warehouse} name={id}>
		{#snippet beside()}
			{#if wh}
				<Badge variant={deactivated ? 'warning' : 'success'}>{capitalised(wh.status)}</Badge>
				{#if declaredInGit(wh)}<DeclaredInGit />{/if}
			{/if}
		{/snippet}
		{#snippet actions()}
			{#if wh}{#key id}<WarehouseSettings warehouse={wh} />{/key}{/if}
		{/snippet}
	</PageHead>

	{#if unauthorized}
		{@render signedOut('this warehouse')}
	{:else if denied || missing}
		<!-- The same words for a hidden and a missing warehouse, so that they do not tell that one exists. -->
		<Empty.Root size="sm" align="start" data-testid="warehouse-not-visible">
			<Empty.Title
				>No warehouse {id} that you can see: it does not exist, or you hold no grant on it.</Empty.Title
			>
			<Empty.Content><ExistingAncestors {scope} kind="warehouse" {id} /></Empty.Content>
		</Empty.Root>
	{:else if failedRead}
		<ReadFailed what="The warehouse" failure={failedRead} onretry={load} />
	{:else if estate}
		<section class="mb-7">
			<h2 class="mb-2 text-base">The estate’s own warehouse</h2>
			<p class="text-muted-foreground my-1 max-w-[78ch] text-sm" data-testid="estate-warehouse">
				The catalog makes this warehouse for itself when it starts. It belongs to no project, and
				nothing needs it: put data in a project’s warehouse. While something lies in it, the sidebar
				shows it to the estate’s administrators. It has no bucket or lifecycle of its own, and it
				cannot be deactivated or deleted.
			</p>
		</section>
		{@render namespaceList()}
	{:else if wh === null}
		<Spinner label="Reading the warehouse…" showLabel />
	{:else}
		<DetailTabs tabs={[...TABS]} active={tab} onselect={address.select} />
		{#if tab === 'overview'}
			<section class="mb-7">
				<h2 class="mb-2 text-base">Details</h2>
				<dl class="flex flex-wrap gap-x-8 gap-y-2 text-sm">
					<Fact name="Project"
						><Link class="underline underline-offset-2" href={projectHref(wh.project)}
							>{wh.project}</Link
						></Fact
					>
					<Fact name="Bucket">{wh.bucket}</Fact>
					<Fact name="Address" code>{wh.root_uri}</Fact>
					<Fact name="What is dropped here"
						>{wh.effective_delete_profile.mode === 'soft'
							? `Can be restored for ${daysInWords(wh.effective_delete_profile.grace_days ?? 0)}`
							: 'Is deleted at once, and cannot be restored'}</Fact
					>
					<Fact name="Created"><Moment at={wh.created_at} /></Fact>
				</dl>
			</section>

			{#if deactivated}
				<DeactivatedWarehouse warehouse={id} />
			{:else}
				{@render namespaceList()}
			{/if}

			<Trash warehouse={id} {scope} {deactivated} />
		{:else if tab === 'connect'}
			{#if deactivated}<DeactivatedWarehouse warehouse={id} />{/if}
			<ConnectSnippets {id} kind="warehouse" />
		{:else}
			<section class="mb-7">
				<h2 class="mb-2 text-base">Access</h2>
				{#key id}
					<ObjectAccess kind="warehouse" {id} />
				{/key}
			</section>
		{/if}
	{/if}
</div>
