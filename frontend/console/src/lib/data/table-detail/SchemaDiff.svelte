<script lang="ts">
	// How a table's schema differs between two versions of its main branch.
	import * as Alert from '@ui-kit/core/alert';
	import * as DiffTable from '@ui-kit/core/diff-table';
	import * as Field from '@ui-kit/core/field';
	import { Select } from '@ui-kit/core/select';
	import { Spinner } from '@ui-kit/core/spinner';
	import { fetchSchemaAt } from '../remote/table-health.api';
	import { schemaDiff } from './schema-diff';

	let {
		table,
		versionOptions,
		currentVersion,
	}: {
		table: string;
		/** Newest first. */
		versionOptions: { value: string; label: string }[];
		currentVersion: number | null;
	} = $props();

	// Until one is picked, the latest version is compared with the one before it.
	let pickedFrom = $state('');
	let pickedTo = $state('');
	const to = $derived(
		pickedTo ||
			(currentVersion !== null ? String(currentVersion) : (versionOptions[0]?.value ?? '')),
	);
	const from = $derived(
		pickedFrom || (versionOptions.find((option) => option.value !== to)?.value ?? ''),
	);

	const beforeRead = $derived(from === '' ? null : fetchSchemaAt({ table, version: Number(from) }));
	const afterRead = $derived(to === '' ? null : fetchSchemaAt({ table, version: Number(to) }));
	const before = $derived(beforeRead?.current);
	const after = $derived(afterRead?.current);
	const failed = $derived(before && !before.ok ? before : after && !after.ok ? after : null);
	const rows = $derived(before?.ok && after?.ok ? schemaDiff(before.data, after.data) : null);
</script>

<section aria-labelledby="schema-diff-heading" class="mt-6 flex flex-col gap-3">
	<h3 id="schema-diff-heading" class="text-sm">Schema changes between two versions</h3>
	{#if versionOptions.length < 2}
		<p class="text-muted-foreground text-sm">
			The log has read fewer than two versions, so there is nothing to compare yet.
		</p>
	{:else}
		<div class="flex flex-wrap items-end gap-3">
			<Field.Root label="From version">
				{#snippet children({ id })}
					<Select
						{id}
						bind:value={() => from, (v) => (pickedFrom = v)}
						ariaLabel="From version"
						options={versionOptions}
					/>
				{/snippet}
			</Field.Root>
			<Field.Root label="To version">
				{#snippet children({ id })}
					<Select
						{id}
						bind:value={() => to, (v) => (pickedTo = v)}
						ariaLabel="To version"
						options={versionOptions}
					/>
				{/snippet}
			</Field.Root>
		</div>
		{#if failed}
			<Alert.Root variant="destructive" size="sm">
				<Alert.Title>
					{failed.status === 403
						? 'You may not read this table’s schema at that version.'
						: `The schema could not be read (HTTP ${failed.status}${failed.detail ? ` — ${failed.detail}` : ''}).`}
				</Alert.Title>
			</Alert.Root>
		{:else if rows === null}
			<Spinner label="Reading the two schemas…" showLabel />
		{:else}
			<DiffTable.Root {rows} columns={{ field: 'Column', detail: 'Type' }}>
				<DiffTable.Header>
					<DiffTable.Title>v{from} to v{to}</DiffTable.Title>
					<DiffTable.Counts />
				</DiffTable.Header>
				<DiffTable.Content aria-label="Schema changes from v{from} to v{to}">
					{#each rows as row (row.key)}<DiffTable.Row {row} />{/each}
				</DiffTable.Content>
				<DiffTable.Footer>
					<DiffTable.Hint>
						{rows.length === 0
							? `The schema is the same at v${from} and v${to}.`
							: 'Columns are matched by name, so a renamed column shows as one removed and one added.'}
					</DiffTable.Hint>
				</DiffTable.Footer>
			</DiffTable.Root>
		{/if}
	{/if}
</section>
