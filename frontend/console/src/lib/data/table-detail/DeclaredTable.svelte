<script lang="ts">
	// The page of a table that is only declared: its name is reserved and it has no version, so the catalog answers 404
	// to any read of its data. Its first rows must be sent as a create; an append is refused until then.
	import { Button } from '@ui-kit/core/button';
	import * as Field from '@ui-kit/core/field';
	import { Textarea } from '@ui-kit/core/textarea';
	import { parentNamespaceOrNull } from '#lib/api/identifiers.ts';
	import WriteGateNote from '#lib/people/WriteGateNote.svelte';
	import { gatesFor } from '#lib/remote/my-permissions.svelte.ts';
	import { writeFailed } from '#lib/write-failed.ts';
	import { createTableWithRows } from '../catalog';
	import { parseJsonRows, rowsToArrow } from '../json-rows';
	import { tablesChanged } from '../remote/catalog.api';
	import { WriteKey } from '../write-key.svelte';

	let { table, onwritten }: { table: string; onwritten: () => Promise<void> } = $props();

	// The first write is a create, which asks the namespace.
	const gates = gatesFor(() => {
		const namespace = parentNamespaceOrNull(table);
		return namespace === null ? null : { kind: 'namespace', id: namespace };
	}, ['can_create_table']);

	const EXAMPLE = '[{ "id": 1, "name": "a" }]';
	let rowsJson = $state('');
	let busy = $state(false);
	let problem = $state<string | null>(null);
	// A retry of a write that got no answer sends the same key, so the catalog creates the table once.
	const writeKey = new WriteKey();

	async function write(): Promise<void> {
		if (busy || !rowsJson.trim()) return;
		problem = null;
		const parsed = parseJsonRows(rowsJson);
		if (!parsed.ok) {
			problem = `Invalid rows: ${parsed.reason}`;
			return;
		}
		let arrow: Uint8Array;
		try {
			arrow = rowsToArrow(parsed.rows);
		} catch (e) {
			problem = `These rows could not be sent: ${e instanceof Error ? e.message : String(e)}`;
			return;
		}
		busy = true;
		// The page may show another table by the time this is answered.
		const written = table;
		try {
			const res = await createTableWithRows({
				table: written,
				arrow,
				key: writeKey.take(rowsJson),
			});
			writeKey.settle(res);
			tablesChanged(written);
			if (res.ok) {
				rowsJson = '';
				await onwritten();
			} else {
				problem = writeFailed(res, {
					act: 'write to this table',
					maybe: 'the rows may have been written',
					rule: 'its first write needs the right to create tables in its namespace',
					repeatable: true,
				});
			}
		} finally {
			busy = false;
		}
	}
</script>

<section
	class="mt-2 mb-6 rounded-lg border px-4.5 py-4 text-sm"
	aria-labelledby="declared-heading"
	data-testid="declared-table"
>
	<h2 id="declared-heading" class="mb-1.5 text-base">Declared, waiting for its first write</h2>
	<p class="text-muted-foreground mb-3 max-w-[78ch]">
		This table's name is reserved and it holds no data yet: no version, no schema, no rows. Its
		first write fixes its schema. Whoever may add tables to its namespace makes it, here or through
		the catalog's Lance REST namespace from any client.
	</p>
	<WriteGateNote gates={gates.all} />
	{#if gates.may('can_create_table')}<form
			class="flex flex-col gap-1.5"
			onsubmit={(e) => {
				e.preventDefault();
				void write();
			}}
		>
			<Field.Root
				label="First rows, as a JSON array of objects"
				description={`For example ${EXAMPLE}.`}
				error={problem}
			>
				{#snippet children(control)}
					<Textarea {...control} class="min-h-[90px] font-mono text-sm" bind:value={rowsJson} />
				{/snippet}
			</Field.Root>
			<div class="flex items-center gap-2.5">
				<Button type="submit" size="sm" disabled={busy || !rowsJson.trim()}>
					{busy ? 'Writing…' : 'Write first rows'}
				</Button>
				{#if !rowsJson.trim()}<span class="text-muted-foreground text-sm"
						>Enter at least one row to write.</span
					>{/if}
			</div>
		</form>{/if}
</section>
