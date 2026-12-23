<script lang="ts">
	// The namespaces directly in a warehouse or a namespace, each with the tables the reader can see in it.
	import * as Table from '@ui-kit/core/table';
	import { leafSegment, namespacesAbove } from '#lib/api/identifiers.ts';
	import Link from '#lib/Link.svelte';
	import { figure } from '#lib/plural.ts';
	import { namespaceHref, type Scope } from '#lib/scope.ts';

	let {
		scope,
		namespaces,
		tables,
		label,
	}: {
		scope: Scope;
		namespaces: readonly string[];
		/** Every table beneath them, or `null` where they are not read. */
		tables: readonly string[] | null;
		/** Names the table: `Namespaces in this warehouse`. */
		label: string;
	} = $props();

	const counted = $derived(
		[...namespaces]
			.sort()
			.map((ns) => ({ ns, count: tables?.filter((t) => namespacesAbove(t).includes(ns)).length })),
	);
</script>

<div class="bg-card overflow-hidden rounded-lg border">
	<Table.Root aria-label={label}>
		<Table.Header>
			<Table.Row class="hover:bg-transparent">
				<Table.Head class="px-3">Namespace</Table.Head>
				<Table.Head class="px-3 text-right">Tables, nested included</Table.Head>
			</Table.Row>
		</Table.Header>
		<Table.Body>
			{#each counted as { ns, count } (ns)}
				<Table.Row>
					<Table.Cell class="px-3"
						><Link
							class="text-foreground underline underline-offset-2"
							href={namespaceHref(scope, ns)}>{leafSegment(ns)}</Link
						></Table.Cell
					>
					<Table.Cell class="text-muted-foreground px-3 text-right tabular-nums"
						>{count === undefined ? 'Not read' : figure(count)}</Table.Cell
					>
				</Table.Row>
			{/each}
		</Table.Body>
	</Table.Root>
</div>
