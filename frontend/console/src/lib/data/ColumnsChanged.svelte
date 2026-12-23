<script lang="ts">
	// The columns that one version of a table added, removed or changed, against the version before it.
	import { Spinner } from '@ui-kit/core/spinner';
	import * as DiffTable from '@ui-kit/core/diff-table';
	import { fetchSchemaAt } from './remote/table-health.api.ts';
	import { schemaDiff } from './table-detail/schema-diff.ts';

	let { table, version }: { table: string; version: number } = $props();

	const beforeRead = $derived(fetchSchemaAt({ table, version: version - 1 }));
	const afterRead = $derived(fetchSchemaAt({ table, version }));
	const before = $derived(beforeRead.current);
	const after = $derived(afterRead.current);
	const rows = $derived(before?.ok && after?.ok ? schemaDiff(before.data, after.data) : null);
</script>

{#if rows !== null && rows.length > 0}
	<DiffTable.Root {rows} columns={{ field: 'Column', detail: 'Type' }}>
		<DiffTable.Content aria-label="The columns v{version} changed">
			{#each rows as row (row.key)}<DiffTable.Row {row} />{/each}
		</DiffTable.Content>
	</DiffTable.Root>
{:else if rows !== null}
	<p>Its columns have the names and types they had in v{version - 1}.</p>
{:else if before !== undefined && after !== undefined}
	<p class="text-muted-foreground">
		{before.ok || before.status !== 404
			? 'Its columns could not be read right now.'
			: `v${version - 1} is gone, so its columns cannot be compared.`}
	</p>
{:else}
	<Spinner label="Reading its columns…" showLabel />
{/if}
