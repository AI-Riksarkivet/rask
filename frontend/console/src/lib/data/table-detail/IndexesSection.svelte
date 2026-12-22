<script lang="ts">
	// A table's indexes, each with a drop, which needs `can_write_data`. There is no create: the catalog builds no index
	// and answers 406, so an index is built on the reader's own compute.
	import * as Alert from '@ui-kit/core/alert';
	import { Badge } from '@ui-kit/core/badge';
	import { Button } from '@ui-kit/core/button';
	import { ConfirmByName } from '@ui-kit/core/confirm-by-name';
	import * as Empty from '@ui-kit/core/empty';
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
	}: {
		table: string;
		/** `null` where they could not be read. */
		indexes: IndexRow[] | null;
		onchanged: () => Promise<void>;
	} = $props();

	let ixBusy = $state(false);
	let ixError = $state<string | null>(null);
	/** The index whose drop is being confirmed. */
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
				// Closed only here: a refusal is shown in the dialog.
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

<section class="mb-5">
	{#if !indexes}
		<p class="text-muted-foreground text-sm">The indexes could not be read right now.</p>
	{:else if indexes.length === 0}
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
