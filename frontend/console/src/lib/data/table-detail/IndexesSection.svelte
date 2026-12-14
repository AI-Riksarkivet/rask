<script lang="ts">
	// #73 index management — list + drop. The catalog builds no index: `create_index` and
	// `create_scalar_index` answer 406 naming the bring-your-own path, so an index is built (or
	// rebuilt) by the caller's own compute against the table, and appears here once committed. Drop
	// stays a catalog route, gated at writer access (can_write_data), behind the index's name, typed.
	//
	// Split out of TableDetail.svelte (#98). Mounted under the parent's `{#key table}`, so the
	// instance never survives a navigation.
	import * as Alert from '@riksarkivet/ui/alert';
	import { Badge } from '@riksarkivet/ui/badge';
	import { Button } from '@riksarkivet/ui/button';
	import { ConfirmByName } from '@riksarkivet/ui/confirm-by-name';
	import * as Empty from '@riksarkivet/ui/empty';
	import { dropTableIndex } from '../remote/catalog.api';

	interface IndexRow {
		index_name?: string;
		columns?: string[];
		index_type?: string | null;
	}

	let {
		table,
		indexes,
		onchanged,
	}: { table: string; indexes: IndexRow[]; onchanged: () => Promise<void> } = $props();

	let ixBusy = $state(false);
	let ixError = $state<string | null>(null);
	/** The index whose drop waits for its name, typed; null while no drop is asked for. */
	let dropping = $state<string | null>(null);
	let confirmOpen = $state(false);

	function askDrop(name: string | undefined): void {
		if (!name) return;
		ixError = null;
		dropping = name;
		confirmOpen = true;
	}

	async function runDropIndex(name: string | undefined): Promise<void> {
		if (ixBusy || !name) return;
		ixBusy = true;
		ixError = null;
		try {
			const res = await dropTableIndex({ table, name });
			if (res.ok) {
				// Closed on success only: a refusal stays beside the typed name, where it can be read.
				confirmOpen = false;
				await onchanged();
			} else if (res.status === 401) {
				ixError = 'Sign in to drop an index.';
			} else if (res.status === 403) {
				ixError = 'Denied: dropping an index needs writer access (can_write_data).';
			} else {
				ixError = res.detail;
			}
		} finally {
			ixBusy = false;
		}
	}
</script>

<!-- Shown in the Settings panel, whose title names it, so it carries no heading of its own. -->
<section class="mb-5">
	{#if indexes.length === 0}
		<Empty.Root size="sm" align="start" class="py-0">
			<Empty.Description class="group-data-[size=sm]/empty:text-sm"
				>No indexes on this table.</Empty.Description
			>
		</Empty.Root>
	{:else}
		<ul class="mb-1.5 flex flex-wrap items-center gap-1.5" aria-label="Indexes on this table">
			{#each indexes as ix (ix.index_name)}
				<li>
					<Badge
						variant="outline"
						class="h-auto gap-1 py-0.5 pr-0.5 font-mono tracking-normal normal-case"
						>{ix.index_name}<span class="text-muted-foreground">
							· {(ix.columns ?? []).join(', ')}{ix.index_type ? ` · ${ix.index_type}` : ''}</span
						>
						<Button
							variant="ghost"
							size="icon-xs"
							class="size-4"
							aria-label="drop index {ix.index_name}"
							disabled={ixBusy}
							onclick={() => askDrop(ix.index_name)}>×</Button
						></Badge
					>
				</li>
			{/each}
		</ul>
	{/if}
	<p class="text-muted-foreground text-sm">
		Indexes are built on your own compute against this table; the catalog does not build them.
	</p>
	{#if ixError && !confirmOpen}
		<Alert.Root live="assertive" variant="destructive" size="sm" class="mt-2 text-[0.8125rem]">
			<Alert.Title>{ixError}</Alert.Title>
		</Alert.Root>
	{/if}
	{#if dropping}
		<ConfirmByName
			bind:open={confirmOpen}
			title="Drop index {dropping}"
			name={dropping}
			actionLabel="Drop index"
			busy={ixBusy}
			error={ixError}
			onconfirm={() => runDropIndex(dropping ?? undefined)}
		>
			The index is removed in a new version of the table. Queries keep working, without it; to have
			it again, build it on your own compute.
		</ConfirmByName>
	{/if}
</section>
