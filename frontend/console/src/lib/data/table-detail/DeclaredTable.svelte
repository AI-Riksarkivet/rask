<script lang="ts">
	// A declared table: its name is reserved and it holds no version, so there is no schema, row,
	// history or index to show, and the routes that read a dataset answer it 404. The one thing to do
	// here is its first write, which the catalog's create route lands into the declared location
	// (`POST /v1/table/{id}/create` with an Arrow body); appending is refused until then.
	import { Button } from '@riksarkivet/ui/button';
	import * as Field from '@riksarkivet/ui/field';
	import { Textarea } from '@riksarkivet/ui/textarea';
	import { createTableWithRows } from '../catalog';
	import { parseJsonRows, rowsToArrow } from '../json-rows';
	import { WriteKey } from '../write-key.svelte';

	let { table, onwritten }: { table: string; onwritten: () => Promise<void> } = $props();

	const EXAMPLE = '[{ "id": 1, "name": "a" }]';
	let rowsJson = $state('');
	let busy = $state(false);
	let problem = $state<string | null>(null);
	// Kept while an unanswered first write of the same rows is retried, so the catalog creates the table once (LH-577).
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
			problem = `Encode failed: ${e instanceof Error ? e.message : String(e)}`;
			return;
		}
		busy = true;
		try {
			const res = await createTableWithRows({ table, arrow, key: writeKey.take(rowsJson) });
			writeKey.settle(res);
			if (res.ok) {
				rowsJson = '';
				await onwritten();
			} else if (res.status === 403) {
				problem = 'Denied: the first write needs create access (can_create_table) here.';
			} else if (writeKey.pending(rowsJson)) {
				problem = `Not confirmed: the table may have been written. Writing again sends the same request, which the catalog applies once. (${res.detail})`;
			} else {
				problem = res.detail;
			}
		} finally {
			busy = false;
		}
	}
</script>

<section
	class="border-border mt-2 mb-6 border px-4.5 py-4 text-sm"
	aria-labelledby="declared-heading"
	data-testid="declared-table"
>
	<h2 id="declared-heading" class="mb-1.5 text-sm">Declared, waiting for its first write</h2>
	<p class="text-muted-foreground mb-3 max-w-[78ch]">
		This table's name is reserved and it holds no data yet: no version, no schema, no rows. Its
		first write fixes its schema. Write it here, or through the catalog's Lance REST namespace from
		any client.
	</p>
	<form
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
				<Textarea
					{...control}
					class="min-h-[90px] font-mono text-[0.8125rem]"
					bind:value={rowsJson}
				/>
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
	</form>
</section>
