<script lang="ts">
	// A table's columns, read only; `SchemaEditor` changes them. One that holds fields opens into them.
	import { ChevronRight } from '@lucide/svelte';
	import { Badge } from '@ui-kit/core/badge';
	import { Button } from '@ui-kit/core/button';
	import * as Table from '@ui-kit/core/table';
	import { SvelteSet } from 'svelte/reactivity';
	import NothingHere from '#lib/NothingHere.svelte';
	import { classificationOf, nestedFields, type SchemaField } from './type-name';
	import TypeName from './TypeName.svelte';

	let { fields }: { fields: SchemaField[] } = $props();

	/** The rest of a wide table waits for the reader, or everything below it would be far down the page. */
	const SHOWN = 25;
	let all = $state(false);

	type Line = { field: SchemaField; path: string; depth: number; holds: SchemaField[] };
	/** The paths of the fields that are open. */
	const open = new SvelteSet<string>();

	function linesOf(level: readonly SchemaField[], above: string, depth: number): Line[] {
		return level.flatMap((field) => {
			const path = `${above}${field.name}`;
			const holds = nestedFields(field);
			const line = { field, path, depth, holds };
			return open.has(path) ? [line, ...linesOf(holds, `${path}.`, depth + 1)] : [line];
		});
	}
	const lines = $derived(linesOf(all ? fields : fields.slice(0, SHOWN), '', 0));
	/** Whether any column opens, so that the names of the others stand in line with it. */
	const opens = $derived(fields.some((field) => nestedFields(field).length > 0));

	function toggle(path: string): void {
		if (!open.delete(path)) open.add(path);
	}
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
				{#each lines as { field, path, depth, holds } (path)}
					{@const description = field.metadata?.description}
					{@const classification = classificationOf(field)}
					<Table.Row>
						<Table.Cell class="whitespace-normal [overflow-wrap:anywhere]">
							<div class="flex items-start gap-1" style:padding-left="{depth * 1.25}rem">
								{#if holds.length > 0}
									<Button
										variant="ghost"
										size="icon-xs"
										class="-my-0.5"
										aria-expanded={open.has(path)}
										aria-label="Fields of {path}"
										onclick={() => toggle(path)}
									>
										<ChevronRight
											aria-hidden="true"
											class={['transition-transform', { 'rotate-90': open.has(path) }]}
										/>
									</Button>
								{:else if opens}
									<span class="w-6 shrink-0"></span>
								{/if}
								<div>
									<span class="font-mono">{field.name}</span>
									{#if classification !== undefined}
										<Badge variant="outline" class="ml-1.5">Classified as {classification}</Badge>
									{/if}
									{#if description}
										<p class="text-muted-foreground text-sm">{description}</p>
									{/if}
								</div>
							</div>
						</Table.Cell>
						<Table.Cell><TypeName {field} /></Table.Cell>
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
