<script lang="ts">
	// #75 on-demand GC, the second half of the maintenance section: preview the versions a retention
	// bound would reclaim (a dry run), then reclaim them behind the table's name, typed. Owner-gated
	// (can_drop) at the catalog. Its bounds, preview and armed confirm are its own; the parent mounts it
	// under the detail page's `{#key table}`, so none of them survives a navigation.
	import { Trash2 } from '@lucide/svelte';
	import * as Alert from '@riksarkivet/ui/alert';
	import { Button } from '@riksarkivet/ui/button';
	import { ConfirmByName } from '@riksarkivet/ui/confirm-by-name';
	import * as Field from '@riksarkivet/ui/field';
	import { Input } from '@riksarkivet/ui/input';
	import { formatBytes } from '@riksarkivet/ui/utils';
	import { DELIMITER } from '#lib/api/identifiers.ts';
	import { type GcPreview } from '../catalog';
	import { previewMaintenance, runMaintenance } from '../remote/catalog.api';

	let { table, onchanged }: { table: string; onchanged: () => Promise<void> } = $props();

	let gcDays = $state<number | null>(null);
	let gcKeep = $state<number | null>(null);
	let gcBusy = $state(false);
	let gcPreview = $state<GcPreview | null>(null);
	let gcResult = $state<string | null>(null);
	let gcError = $state<string | null>(null);
	let gcConfirm = $state(false);
	const gcHasBound = $derived(gcDays != null || gcKeep != null);
	/** A preview states what ITS bounds reclaim, and the reclaim sends the current ones: changing either
	 *  bound drops the preview, so "Reclaim now" is offered only for the bounds that were previewed. */
	function setBound(next: () => void): void {
		next();
		gcPreview = null;
		gcConfirm = false;
	}
	/** What the reclaim asks to be typed: the table's own name, its last segment. */
	const tableName = $derived(table.slice(table.lastIndexOf(DELIMITER) + 1));

	function gcFail(status: number, detail: string): void {
		if (status === 401) gcError = 'Sign in to run garbage collection.';
		else if (status === 403)
			gcError =
				'Denied: garbage collection needs the access level that may drop this table (can_drop).';
		else gcError = detail;
	}

	async function runGcPreview(): Promise<void> {
		if (gcBusy || !gcHasBound) return;
		gcBusy = true;
		gcError = null;
		gcResult = null;
		gcConfirm = false;
		const bounds = { retention_days: gcDays, retain_versions: gcKeep };
		try {
			const res = await previewMaintenance({ table, bounds });
			// An answer for bounds edited while it was in flight is not the preview of the current ones.
			const current = bounds.retention_days === gcDays && bounds.retain_versions === gcKeep;
			if (!res.ok) gcFail(res.status, res.detail);
			else if (current) gcPreview = res.data;
		} finally {
			gcBusy = false;
		}
	}

	async function runGc(): Promise<void> {
		if (gcBusy || !gcHasBound) return;
		gcBusy = true;
		gcError = null;
		try {
			const res = await runMaintenance({
				table,
				bounds: { retention_days: gcDays, retain_versions: gcKeep },
			});
			if (res.ok) {
				gcResult = `Reclaimed ${res.data.old_versions_removed} version(s) · ${formatBytes(res.data.bytes_removed)}.`;
				gcPreview = null;
				// Closed on success only: a refusal stays beside the typed name, where it can be read.
				gcConfirm = false;
				await onchanged(); // GC changed the version set — refresh
			} else gcFail(res.status, res.detail);
		} finally {
			gcBusy = false;
		}
	}
</script>

<div class="border-border/45 mt-3.5 border-t pt-3" role="group" aria-labelledby="gc-heading">
	<h3 id="gc-heading" class="mb-2 text-[0.8125rem]">Garbage collection</h3>
	<div class="flex items-end gap-2">
		<Field.Root label="older than (days)">
			{#snippet children(control)}
				<Input
					{...control}
					class="h-7 w-28 font-mono text-[0.8125rem]"
					type="number"
					min="1"
					bind:value={() => gcDays, (v) => setBound(() => (gcDays = v))}
					placeholder="any age"
				/>
			{/snippet}
		</Field.Root>
		<Field.Root label="keep last">
			{#snippet children(control)}
				<Input
					{...control}
					class="h-7 w-28 font-mono text-[0.8125rem]"
					type="number"
					min="1"
					bind:value={() => gcKeep, (v) => setBound(() => (gcKeep = v))}
					placeholder="—"
				/>
			{/snippet}
		</Field.Root>
		<Button variant="ghost" size="sm" disabled={gcBusy || !gcHasBound} onclick={runGcPreview}>
			Preview
		</Button>
	</div>
	{#if gcPreview}
		<p class="text-muted-foreground mt-2 text-sm">
			{gcPreview.eligible_versions.length} version{gcPreview.eligible_versions.length === 1
				? ''
				: 's'}
			reclaimable
			{#if gcPreview.eligible_versions.length}(v{gcPreview.eligible_versions.join(', v')}){/if}
			· {gcPreview.total_versions} total, current v{gcPreview.current_version}.
			{#if Object.keys(gcPreview.protected_tags).length}
				Protected by tags: {Object.entries(gcPreview.protected_tags)
					.map(([t, v]) => `${t}→v${v}`)
					.join(', ')}.
			{/if}
		</p>
		{#if gcPreview.eligible_versions.length}
			<Button
				size="sm"
				class="mt-2"
				disabled={gcBusy}
				onclick={() => {
					gcError = null;
					gcConfirm = true;
				}}
			>
				<Trash2 size={12} /> Reclaim now
			</Button>
			<ConfirmByName
				bind:open={gcConfirm}
				title="Reclaim old versions of {tableName}"
				name={tableName}
				actionLabel="Confirm reclaim"
				busy={gcBusy}
				error={gcError}
				onconfirm={runGc}
			>
				{gcPreview.eligible_versions.length} old version{gcPreview.eligible_versions.length === 1
					? ''
					: 's'} and the files only they use are deleted for good. The current version and every tagged
				version stay.
			</ConfirmByName>
		{/if}
	{/if}
	{#if gcResult}
		<Alert.Root variant="success" size="sm" class="mt-2 text-[0.8125rem]">
			<Alert.Title>{gcResult}</Alert.Title>
		</Alert.Root>
	{/if}
	{#if gcError && !gcConfirm}
		<Alert.Root live="assertive" variant="destructive" size="sm" class="mt-2 text-[0.8125rem]">
			<Alert.Title>{gcError}</Alert.Title>
		</Alert.Root>
	{/if}
</div>
