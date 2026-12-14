<script lang="ts">
	// #85 row ops — update/delete rows by SQL predicate (writer-gated can_write_data). Update carries
	// the wire's [[column, expression], …] SET list. A delete, and an update with no predicate (which
	// rewrites every row), wait for the table's name, typed. The affected-row count comes from the update response; the delete wire has
	// no count (only the new version), stated honestly.
	//
	// Split out of TableDetail.svelte (#98). Mounted under the parent's `{#key table}`, so the
	// instance never survives a navigation — a predicate (or an armed delete confirm) typed on
	// table A cannot fire against B.
	import * as Alert from '@riksarkivet/ui/alert';
	import { Button } from '@riksarkivet/ui/button';
	import { ConfirmByName } from '@riksarkivet/ui/confirm-by-name';
	import * as Field from '@riksarkivet/ui/field';
	import { Input } from '@riksarkivet/ui/input';
	import { DELIMITER } from '#lib/api/identifiers.ts';
	import { deleteRows, updateRows } from '../remote/catalog.api';

	let { table, onchanged }: { table: string; onchanged: () => Promise<void> } = $props();

	let rowPredicate = $state('');
	let rowSets = $state<{ column: string; expression: string }[]>([{ column: '', expression: '' }]);
	let rowBusy = $state(false);
	let rowMsg = $state<{ ok: boolean; text: string } | null>(null);
	/** Which write waits for the table's name, typed: a delete, or an update of every row. */
	let confirming = $state<'delete' | 'update-all' | null>(null);
	let confirmOpen = $state(false);
	/** What a confirmation asks to be typed: the table's own name, its last segment. */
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
	// A HALF-filled pair (column without expression, or vice versa) must BLOCK the update — silently
	// dropping it would apply a different write than the one on screen (audit 2026-07-23). Fully-empty
	// extra pairs stay ignorable (the "+ add SET pair" affordance always leaves one around).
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
				await onchanged(); // the update bumped the version — refresh stats + versions
			} else rowFail(res.status, res.detail);
		} catch (err) {
			// the parse boundary throws on a wire-contract drift — surface it, never render from a lie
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
				// the delete wire carries no row count — surface the new version honestly instead
				rowMsg = {
					ok: true,
					text: `Deleted rows matching the predicate${res.data.version != null ? ` → v${res.data.version}` : ''}.`,
				};
				// Closed on success only: a refusal stays beside the typed name, where it can be read.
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

<!-- Shown in the Settings panel, whose title names it, so it carries no heading of its own. -->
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
