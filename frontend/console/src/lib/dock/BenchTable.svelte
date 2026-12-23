<script lang="ts">
	// Names the table on the bench and picks another.
	import { leafSegment, parentNamespace, warehouseOf } from '#lib/api/identifiers.ts';
	import { catalogPath } from '#lib/catalog-trail.ts';
	import { fetchTables } from '#lib/data/remote/catalog.api.ts';
	import { fetchWarehouse } from '#lib/data/remote/warehouses.api.ts';
	import { putOnBench } from '#lib/dock/bench.svelte.ts';
	import { failedInWords } from '#lib/failed-in-words.ts';
	import Link, { TEXT_LINK } from '#lib/Link.svelte';
	import PickField from '#lib/PickField.svelte';
	import { tableHref } from '#lib/scope.ts';
	import { SettledText } from '#lib/settled-text.svelte.ts';

	let { table }: { table: string | null } = $props();

	const uid = $props.id();
	/** How many tables are offered at a time. */
	const OFFERED = 50;

	const text = new SettledText();
	const read = $derived(
		fetchTables(text.settled === '' ? { enough: OFFERED } : { q: text.settled, enough: OFFERED }),
	);
	const answer = $derived(read.current);
	const rows = $derived(
		(answer?.ok ? answer.data.tables : [])
			.filter(({ name }) => name.toLowerCase().includes(text.typed.trim().toLowerCase()))
			.map(({ name }) => ({
				value: name,
				label: leafSegment(name),
				detail: catalogPath(parentNamespace(name)),
			})),
	);

	const warehouseRead = $derived(table === null ? null : fetchWarehouse(warehouseOf(table)));
	const warehouse = $derived(warehouseRead?.current);
	const scope = $derived(warehouse?.ok ? warehouse.data.project : null);
</script>

<div class="flex items-center gap-3 border-b px-3 py-2 text-sm">
	<label for="{uid}-table">Table</label>
	<div class="w-full max-w-md">
		<PickField
			id="{uid}-table"
			bind:value={() => table ?? '', (next) => putOnBench(next)}
			bind:typed={() => text.typed, (next) => (next === '' ? text.clear() : text.type(next))}
			label="Table"
			shown={table === null ? '' : catalogPath(table)}
			groups={[{ heading: 'Tables', rows }]}
			noun={{ one: 'table', other: 'tables' }}
			placeholder="Choose a table"
			searchPlaceholder="part of a table’s name"
			empty="Type a part of its name."
			loading={!text.current || answer === undefined}
		/>
	</div>
	{#if table !== null}
		<Link class={TEXT_LINK} href={tableHref(scope, table)}>Open its page</Link>
	{/if}
	{#if answer?.ok === false}
		<p class="text-muted-foreground" role="status">
			The tables could not be listed: {failedInWords(answer)}.
		</p>
	{/if}
</div>
