<script lang="ts">
	// Updates or deletes the rows a SQL filter picks. Needs `can_write_data`. A delete, and an update with no filter,
	// which changes every row, need the table's name typed.
	import { Plus } from '@lucide/svelte';
	import * as Alert from '@ui-kit/core/alert';
	import { Button } from '@ui-kit/core/button';
	import * as Field from '@ui-kit/core/field';
	import { Input } from '@ui-kit/core/input';
	import type { ApiFailure } from '#lib/api/client.ts';
	import { leafSegment } from '#lib/api/identifiers.ts';
	import { ConfirmByName } from '@ui-kit/core/confirm-by-name';
	import { plural } from '#lib/plural.ts';
	import { formInPanel } from '#lib/settings/open-forms.ts';
	import { writeFailed } from '#lib/write-failed.ts';
	import { deleteRows, updateRows } from '../remote/catalog.api';

	let { table, onchanged }: { table: string; onchanged: () => Promise<void> } = $props();

	let rowPredicate = $state('');
	let rowSets = $state<{ column: string; expression: string }[]>([{ column: '', expression: '' }]);
	let rowBusy = $state(false);
	let rowMsg = $state<{ ok: boolean; text: string } | null>(null);
	const asked = (): string => JSON.stringify([rowPredicate, rowSets]);
	/** What the form held when a write of it was last made, or nothing. */
	let written = $state(asked());
	formInPanel({ typed: () => asked() !== written, busy: () => rowBusy });
	/** The write being confirmed. */
	let confirming = $state<'delete' | 'update-all' | null>(null);
	let confirmOpen = $state(false);
	/** What must be typed to confirm. */
	const tableName = $derived(leafSegment(table));
	const confirmError = $derived(rowMsg && !rowMsg.ok ? rowMsg.text : null);

	function ask(kind: 'delete' | 'update-all'): void {
		rowMsg = null;
		confirming = kind;
		confirmOpen = true;
	}

	function update(): void {
		if (rowPredicate.trim()) void runUpdateRows();
		else ask('update-all');
	}
	const rowSetPairs = $derived(
		rowSets
			.map((s) => [s.column.trim(), s.expression.trim()] as [string, string])
			.filter(([column, expression]) => column && expression),
	);
	// A pair with only one half filled in blocks the update: left out, the write would not be the one on screen.
	const rowSetPartial = $derived(
		rowSets.some((s) => (s.column.trim() === '') !== (s.expression.trim() === '')),
	);

	function rowFail(failure: ApiFailure, done: 'changed' | 'been deleted'): void {
		rowMsg = {
			ok: false,
			text: writeFailed(failure, {
				act: 'change this table’s rows',
				maybe: `the rows may have ${done}`,
				rule: 'that needs write access to it',
			}),
		};
	}
	/** Where a write went, and the way back from it. */
	const wrote = (version: number | null | undefined): string =>
		version == null
			? 'The version before it can be restored, on Versions.'
			: `That is v${version}, and the version before it can be restored, on Versions.`;

	async function runUpdateRows(): Promise<void> {
		const sets = rowSetPairs;
		if (rowBusy || sets.length === 0 || rowSetPartial) return;
		const sent = asked();
		rowBusy = true;
		rowMsg = null;
		try {
			const res = await updateRows({
				table,
				predicate: rowPredicate.trim() || null,
				updates: sets,
			});
			if (res.ok) {
				rowMsg = {
					ok: true,
					text: `Updated ${plural(res.data.updated_rows, 'row')}. ${wrote(res.data.version)}`,
				};
				confirmOpen = false;
				written = sent;
				await onchanged();
			} else rowFail(res, 'changed');
		} finally {
			rowBusy = false;
		}
	}

	async function runDeleteRows(): Promise<void> {
		const predicate = rowPredicate.trim();
		if (rowBusy || !predicate) return;
		const sent = asked();
		rowBusy = true;
		rowMsg = null;
		try {
			const res = await deleteRows({ table, predicate });
			if (res.ok) {
				// The answer to a delete has no row count.
				rowMsg = {
					ok: true,
					text: `Deleted the rows where ${predicate}. ${wrote(res.data.version)}`,
				};
				// Closed only here: a refusal is shown in the dialog.
				confirmOpen = false;
				written = sent;
				await onchanged();
			} else rowFail(res, 'been deleted');
		} finally {
			rowBusy = false;
		}
	}
</script>

<section class="mb-5">
	<p class="text-muted-foreground mb-2 max-w-[78ch] text-sm">
		An update without a filter changes every row, and a delete needs one. Each writes a new version,
		and the version before it can be restored on Versions.
	</p>
	<Field.Root label="Row filter" class="mb-1.5">
		{#snippet children(control)}
			<Input {...control} class="font-mono" bind:value={rowPredicate} placeholder="id > 3" />
		{/snippet}
	</Field.Root>
	{#each rowSets as s, i (i)}
		<div class="mb-1.5 flex items-end gap-2">
			<Field.Root label="Column {i + 1}" class="w-44">
				{#snippet children(control)}
					<Input {...control} class="font-mono" bind:value={s.column} />
				{/snippet}
			</Field.Root>
			<Field.Root label="New value {i + 1}" class="flex-1">
				{#snippet children(control)}
					<Input {...control} class="font-mono" bind:value={s.expression} placeholder="price * 2" />
				{/snippet}
			</Field.Root>
		</div>
	{/each}
	<Button
		variant="ghost"
		size="sm"
		onclick={() => (rowSets = [...rowSets, { column: '', expression: '' }])}
	>
		<Plus aria-hidden="true" /> Add a column
	</Button>
	{#if rowSetPartial}
		<Alert.Root variant="warning" size="sm" role="status" class="text-sm">
			<Alert.Title>
				A column is missing its new value, or a new value its column. Fill in both, or clear both.
			</Alert.Title>
		</Alert.Root>
	{/if}
	<div class="mt-1.5 flex flex-wrap items-center gap-2.5">
		<Button
			size="sm"
			disabled={rowBusy || rowSetPairs.length === 0 || rowSetPartial}
			onclick={update}
		>
			{rowBusy ? 'Working…' : 'Update rows'}
		</Button>
		<Button
			variant="destructive"
			size="sm"
			disabled={rowBusy || !rowPredicate.trim()}
			onclick={() => ask('delete')}
		>
			Delete rows
		</Button>
		{#if rowMsg && !(confirmOpen && !rowMsg.ok)}
			<Alert.Root
				live={rowMsg.ok ? 'polite' : 'assertive'}
				variant={rowMsg.ok ? 'success' : 'destructive'}
				size="sm"
				class="w-auto text-sm"
			>
				<Alert.Title>{rowMsg.text}</Alert.Title>
			</Alert.Root>
		{/if}
	</div>
	{#if confirming === 'delete'}
		<ConfirmByName
			bind:open={confirmOpen}
			title="Delete rows from {tableName}"
			name={tableName}
			actionLabel="Delete rows"
			busy={rowBusy}
			error={confirmError}
			onconfirm={runDeleteRows}
		>
			Every row matching <code class="font-mono">{rowPredicate.trim()}</code> is deleted in a new version.
			Earlier versions keep the rows until they are cleaned up.
		</ConfirmByName>
	{:else if confirming === 'update-all'}
		<ConfirmByName
			bind:open={confirmOpen}
			title="Update every row of {tableName}"
			name={tableName}
			actionLabel="Update every row"
			busy={rowBusy}
			error={confirmError}
			onconfirm={runUpdateRows}
		>
			No filter is set, so every row of the table is rewritten in a new version. Earlier versions
			keep the old values until they are cleaned up.
		</ConfirmByName>
	{/if}
</section>
