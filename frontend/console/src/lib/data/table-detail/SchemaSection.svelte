<script lang="ts">
	// The table's schema, read: each column, its type and whether it may hold nulls. Changing a column is a write
	// behind the table's Settings menu (`SchemaEditor`), so this page reads first.
	import * as Empty from '@riksarkivet/ui/empty';
	import * as Table from '@riksarkivet/ui/table';
	import { typeName, type SchemaField } from './type-name';

	let { fields }: { fields: SchemaField[] } = $props();
</script>

<section aria-labelledby="schema-heading" class="flex flex-col gap-2">
	<h2
		id="schema-heading"
		class="text-muted-foreground text-[0.6875rem] tracking-[0.07em] uppercase"
	>
		Schema
	</h2>
	{#if fields.length === 0}
		<Empty.Root size="sm" align="start">
			<Empty.Description>The schema of this table could not be read.</Empty.Description>
		</Empty.Root>
	{:else}
		<Table.Root aria-labelledby="schema-heading">
			<Table.Header>
				<Table.Row>
					<Table.Head>Column</Table.Head>
					<Table.Head>Type</Table.Head>
					<Table.Head>Nulls</Table.Head>
				</Table.Row>
			</Table.Header>
			<Table.Body>
				{#each fields as field (field.name)}
					<Table.Row>
						<Table.Cell class="font-mono whitespace-normal [overflow-wrap:anywhere]"
							>{field.name}</Table.Cell
						>
						<Table.Cell class="font-mono whitespace-normal [overflow-wrap:anywhere]"
							>{typeName(field.type)}</Table.Cell
						>
						<Table.Cell>{field.nullable ? 'Allowed' : 'Not allowed'}</Table.Cell>
					</Table.Row>
				{/each}
			</Table.Body>
		</Table.Root>
	{/if}
</section>
