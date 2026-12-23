<script lang="ts">
	// A table's columns, read only; `SchemaEditor` changes them.
	import { Button } from '@ui-kit/core/button';
	import * as Table from '@ui-kit/core/table';
	import { typeName, type SchemaField } from './type-name';
	import NothingHere from '#lib/NothingHere.svelte';

	let { fields }: { fields: SchemaField[] } = $props();

	/** The rest of a wide table waits for the reader, or everything below it would be far down the page. */
	const SHOWN = 25;
	let all = $state(false);
</script>

<section aria-labelledby="schema-heading" class="flex flex-col gap-2">
	<h2 id="schema-heading" class="text-base">Schema</h2>
	{#if fields.length === 0}
		<NothingHere>The schema of this table could not be read.</NothingHere>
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
				{#each all ? fields : fields.slice(0, SHOWN) as field (field.name)}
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
		{#if fields.length > SHOWN && !all}
			<Button variant="ghost" size="sm" class="self-start" onclick={() => (all = true)}
				>Show all {fields.length} columns</Button
			>
		{/if}
	{/if}
</section>
