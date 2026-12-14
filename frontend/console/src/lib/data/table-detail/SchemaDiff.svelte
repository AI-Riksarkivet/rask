<script lang="ts">
	// The table's schema at two versions of main, side by side as a diff: each column added, removed, or changed in
	// type or nullability. Each side is the spec's `describe` at that version, read once per (table, version) and
	// kept by the read layer. The versions offered are the ones the commit log has read.
	import * as Alert from '@riksarkivet/ui/alert';
	import * as DiffTable from '@riksarkivet/ui/diff-table';
	import { Select } from '@riksarkivet/ui/select';
	import { Spinner } from '@riksarkivet/ui/spinner';
	import { fetchSchemaAt } from '../remote/table-health.api';
	import { schemaDiff } from './schema-diff';

	let {
		table,
		versionOptions,
		currentVersion,
	}: {
		table: string;
		/** The versions the log has read, newest first. */
		versionOptions: { value: string; label: string }[];
		currentVersion: number | null;
	} = $props();

	// Unset, the diff compares the version before the latest with the latest; a pick replaces either side.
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
	<h3
		id="schema-diff-heading"
		class="text-muted-foreground text-[0.6875rem] tracking-[0.07em] uppercase"
	>
		Schema changes between two versions
	</h3>
	{#if versionOptions.length < 2}
		<p class="text-muted-foreground text-[0.8125rem]">
			The log has read fewer than two versions, so there is nothing to compare yet.
		</p>
	{:else}
		<div class="flex flex-wrap items-end gap-3">
			<div class="flex flex-col gap-1.5">
				<span class="text-foreground text-xs" aria-hidden="true">From version</span>
				<Select
					bind:value={() => from, (v) => (pickedFrom = v)}
					ariaLabel="From version"
					options={versionOptions}
				/>
			</div>
			<div class="flex flex-col gap-1.5">
				<span class="text-foreground text-xs" aria-hidden="true">To version</span>
				<Select
					bind:value={() => to, (v) => (pickedTo = v)}
					ariaLabel="To version"
					options={versionOptions}
				/>
			</div>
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
