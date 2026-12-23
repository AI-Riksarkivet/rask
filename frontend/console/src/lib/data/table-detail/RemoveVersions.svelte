<script lang="ts">
	// Removes old versions of a table now, by a bound of the reader's own: it names the versions first, and removes them once
	// the table's name is typed. Needs `can_drop`.
	import * as Alert from '@ui-kit/core/alert';
	import { Button } from '@ui-kit/core/button';
	import * as Field from '@ui-kit/core/field';
	import { Input } from '@ui-kit/core/input';
	import { leafSegment } from '#lib/api/identifiers.ts';
	import { ConfirmByName } from '@ui-kit/core/confirm-by-name';
	import { failedInWords } from '#lib/failed-in-words.ts';
	import { plural } from '#lib/plural.ts';
	import { formInPanel } from '#lib/settings/open-forms.ts';
	import { MODIFIERS_ONLY, writeFailed } from '#lib/write-failed.ts';
	import type { GcPreview } from '../catalog';
	import { keptByTags, versionsInWords } from '../commit-words.ts';
	import { deleteTableVersions, previewMaintenance } from '../remote/catalog.api';

	let { table, onchanged }: { table: string; onchanged: () => Promise<void> } = $props();

	let days = $state<number | null>(null);
	let newest = $state<number | null>(null);
	let busy = $state(false);
	let preview = $state.raw<GcPreview | null>(null);
	let done = $state<string | null>(null);
	let error = $state<string | null>(null);
	let asking = $state(false);
	const bounded = $derived(days !== null || newest !== null);
	const name = $derived(leafSegment(table));
	const going = $derived(preview?.eligible_versions ?? []);

	formInPanel({ typed: () => bounded && done === null, busy: () => busy });

	/** Drops the preview, whose versions the bounds no longer name. */
	function change(next: () => void): void {
		next();
		preview = null;
		asking = false;
		done = null;
		error = null;
	}

	async function look(): Promise<void> {
		if (busy || !bounded) return;
		busy = true;
		error = null;
		done = null;
		const bounds = { retention_days: days, retain_versions: newest };
		try {
			const res = await previewMaintenance({ table, bounds });
			// The bounds may have been edited while the preview was out.
			const current = bounds.retention_days === days && bounds.retain_versions === newest;
			if (!res.ok) error = `Which versions would go could not be read: ${failedInWords(res)}.`;
			else if (current) preview = res.data;
		} finally {
			busy = false;
		}
	}

	/** The spec's code for a version that a tag or a branch holds. */
	const HELD = 19;

	/** Removes the versions that were shown and no others: the same bounds would name more once someone wrote again. */
	async function remove(): Promise<void> {
		if (busy || going.length === 0) return;
		busy = true;
		error = null;
		try {
			const res = await deleteTableVersions({ table, versions: going });
			if (res.ok) {
				done = `Removed ${plural(res.data, 'version')}.`;
				preview = null;
				// Closed only here: a refusal is shown in the dialog.
				asking = false;
				await onchanged();
			} else
				error =
					res.code === HELD
						? 'Nothing was removed: a tag or a branch holds one of them now. Look again at which would go.'
						: writeFailed(res, {
								act: 'remove old versions of this table',
								maybe: 'some versions may have been removed',
								rule: MODIFIERS_ONLY,
							});
		} finally {
			busy = false;
		}
	}
</script>

<section class="flex flex-col gap-3" aria-labelledby="remove-versions">
	<div class="flex flex-col gap-1">
		<h3 id="remove-versions" class="text-sm">Remove old versions now</h3>
		<p class="text-muted-foreground text-sm">
			Fill in an age, a number to keep, or both. Nothing is removed before you have seen which.
		</p>
	</div>
	<div class="flex flex-wrap items-end gap-2">
		<Field.Root label="Older than (days)">
			{#snippet children(control)}
				<Input
					{...control}
					class="w-36"
					type="number"
					min="1"
					bind:value={() => days, (v) => change(() => (days = v))}
					placeholder="Any age"
				/>
			{/snippet}
		</Field.Root>
		<Field.Root label="But keep the newest">
			{#snippet children(control)}
				<Input
					{...control}
					class="w-36"
					type="number"
					min="1"
					bind:value={() => newest, (v) => change(() => (newest = v))}
					placeholder="1"
				/>
			{/snippet}
		</Field.Root>
		<Button variant="secondary" disabled={busy || !bounded} onclick={look}>
			Show which would go
		</Button>
	</div>
	{#if preview !== null}
		<p class="text-sm" data-testid="versions-to-go">
			{#if going.length === 0}
				No version would go.
			{:else}
				<strong>{plural(going.length, 'version')}</strong> of {preview.total_versions} would go: {versionsInWords(
					going,
				)}.
			{/if}
			{keptByTags(preview.protected_tags)}
		</p>
		{#if going.length > 0}
			<Button
				variant="destructive"
				size="sm"
				class="self-start"
				disabled={busy}
				onclick={() => {
					error = null;
					asking = true;
				}}
			>
				Remove {plural(going.length, 'version')}…
			</Button>
		{/if}
	{/if}
	{#if done}
		<Alert.Root variant="success" size="sm"><Alert.Title>{done}</Alert.Title></Alert.Root>
	{/if}
	{#if error && !asking}
		<Alert.Root live="assertive" variant="destructive" size="sm">
			<Alert.Title>{error}</Alert.Title>
		</Alert.Root>
	{/if}
</section>

<ConfirmByName
	bind:open={asking}
	title="Remove {plural(going.length, 'old version')} of {name}"
	{name}
	actionLabel="Remove for good"
	{busy}
	{error}
	onconfirm={remove}
>
	{versionsInWords(going)} can then no longer be read or restored, and the files that only {going.length ===
	1
		? 'it uses'
		: 'they use'} are deleted. This cannot be undone. The table itself does not change.
</ConfirmByName>
