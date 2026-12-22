<script lang="ts">
	// Updates or deletes the rows a SQL filter picks. Needs `can_write_data`. A delete, and an update with no filter,
	// which changes every row, need the table's name typed.
	import * as Alert from '@ui-kit/core/alert';
	import { Button } from '@ui-kit/core/button';
	import { ConfirmByName } from '@ui-kit/core/confirm-by-name';
	import * as Field from '@ui-kit/core/field';
	import { Input } from '@ui-kit/core/input';
	import { DELIMITER } from '#lib/api/identifiers.ts';
	import { deleteRows, updateRows } from '../remote/catalog.api';

	let { table, onchanged }: { table: string; onchanged: () => Promise<void> } = $props();

	let rowPredicate = $state('');
	let rowSets = $state<{ column: string; expression: string }[]>([{ column: '', expression: '' }]);
	let rowBusy = $state(false);
	let rowMsg = $state<{ ok: boolean; text: string } | null>(null);
	/** The write being confirmed. */
	let confirming = $state<'delete' | 'update-all' | null>(null);
	let confirmOpen = $state(false);
	/** What must be typed to confirm. */
	const tableName = $derived(table.slice(table.lastIndexOf(DELIMITER) + 1));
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

	function rowFail(status: number, detail: string): void {
		if (status === 401) rowMsg = { ok: false, text: 'Sign in to change rows.' };
		else if (status === 403)
			rowMsg = {
				ok: false,
				text: 'You may not change this table’s rows: that needs write access to it.',
			};
		else rowMsg = { ok: false, text: detail };
	}

	async function runUpdateRows(): Promise<void> {
		const sets = rowSetPairs;
		if (rowBusy || sets.length === 0 || rowSetPartial) return;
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
					text: `Updated ${res.data.updated_rows} row${res.data.updated_rows === 1 ? '' : 's'} → v${res.data.version}.`,
				};
				confirmOpen = false;
				await onchanged();
			} else rowFail(res.status, res.detail);
		} catch (err) {
			rowMsg = { ok: false, text: `update response drifted from the contract: ${String(err)}` };
		} finally {
			rowBusy = false;
		}
	}

	async function runDeleteRows(): Promise<void> {
		const predicate = rowPredicate.trim();
		if (rowBusy || !predicate) return;
		rowBusy = true;
		rowMsg = null;
		try {
			const res = await deleteRows({ table, predicate });
			if (res.ok) {
				// The answer to a delete has no row count.
				rowMsg = {
					ok: true,
					text: `Deleted rows matching the predicate${res.data.version != null ? ` → v${res.data.version}` : ''}.`,
				};
				// Closed only here: a refusal is shown in the dialog.
				confirmOpen = false;
				await onchanged();
			} else rowFail(res.status, res.detail);
		} catch (err) {
			rowMsg = { ok: false, text: `delete response drifted from the contract: ${String(err)}` };
		} finally {
			rowBusy = false;
		}
	}
</script>

<section class="mb-5">
	<p class="text-muted-foreground mb-2 max-w-[78ch] text-sm">
		A SQL filter over the table's columns picks the rows. Update sets each column below to its new
		value in the rows it matches (no filter changes every row); delete removes them (a filter is
		required). Both need writer access.
	</p>
	<Field.Root label="Row filter" class="mb-1.5">
		{#snippet children(control)}
			<Input
				{...control}
				class="h-7 font-mono text-[0.8125rem]"
				bind:value={rowPredicate}
				placeholder="id > 3"
			/>
		{/snippet}
	</Field.Root>
	{#each rowSets as s, i (i)}
		<div class="mb-1.5 flex items-end gap-2">
			<Field.Root label="Column {i + 1}" class="w-44">
				{#snippet children(control)}
					<Input {...control} class="h-7 font-mono text-[0.8125rem]" bind:value={s.column} />
				{/snippet}
			</Field.Root>
			<Field.Root label="New value {i + 1}" class="flex-1">
				{#snippet children(control)}
					<Input
						{...control}
						class="h-7 font-mono text-[0.8125rem]"
						bind:value={s.expression}
						placeholder="price * 2"
					/>
				{/snippet}
			</Field.Root>
		</div>
	{/each}
	<Button
		variant="ghost"
		size="sm"
		onclick={() => (rowSets = [...rowSets, { column: '', expression: '' }])}
	>
		+ add a column
	</Button>
	{#if rowSetPartial}
		<Alert.Root variant="warning" size="sm" role="status" class="text-[0.8125rem]">
			<Alert.Title>
				A column is missing its new value, or a new value its column. Fill in both or clear both; a
				half-filled pair is never dropped silently.
			</Alert.Title>
		</Alert.Root>
	{/if}
	<div class="mt-1.5 flex flex-wrap items-center gap-2.5">
		<Button
			size="sm"
			disabled={rowBusy || rowSetPairs.length === 0 || rowSetPartial}
			onclick={update}
		>
			{rowBusy ? '…' : 'Update rows'}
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
				class="w-auto text-[0.8125rem]"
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
