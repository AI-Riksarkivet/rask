<script lang="ts">
	// Appends rows typed as JSON to a table. Needs `can_write_data`.
	import * as Alert from '@ui-kit/core/alert';
	import { Button } from '@ui-kit/core/button';
	import * as Field from '@ui-kit/core/field';
	import { Textarea } from '@ui-kit/core/textarea';
	import { insertRows } from '../catalog';
	import { parseJsonRows, rowsToArrow } from '../json-rows';
	import { WriteKey } from '../write-key.svelte';

	let { table, onchanged }: { table: string; onchanged: () => Promise<void> } = $props();

	const EXAMPLE = '[{ "id": 1, "name": "a" }]';
	let insertJson = $state('');
	let insertBusy = $state(false);
	let insertMsg = $state<{ ok: boolean; text: string } | null>(null);
	// A retry of an insert that got no answer sends the same key, so the catalog appends the rows once.
	const writeKey = new WriteKey();

	async function runInsert(): Promise<void> {
		if (insertBusy || !insertJson.trim()) return;
		insertBusy = true;
		insertMsg = null;
		const parsed = parseJsonRows(insertJson);
		if (!parsed.ok) {
			insertMsg = { ok: false, text: `Invalid rows: ${parsed.reason}` };
			insertBusy = false;
			return;
		}
		const rows = parsed.rows;
		try {
			// The catalog casts the rows to the table's schema, and refuses those it cannot cast.
			const arrow = rowsToArrow(rows);
			const res = await insertRows({ table, arrow, key: writeKey.take(insertJson) });
			writeKey.settle(res);
			if (res.ok) {
				insertMsg = {
					ok: true,
					text: `Inserted ${rows.length} row${rows.length === 1 ? '' : 's'}.`,
				};
				insertJson = '';
				await onchanged();
			} else if (res.status === 401) {
				insertMsg = { ok: false, text: 'Sign in to insert rows.' };
			} else if (res.status === 403) {
				insertMsg = {
					ok: false,
					text: 'Denied: inserting rows needs writer access (can_write_data).',
				};
			} else if (writeKey.pending(insertJson)) {
				insertMsg = {
					ok: false,
					text: `Not confirmed: the rows may have been appended. Retry sends the same insert, which the catalog appends once. (${res.detail})`,
				};
			} else {
				insertMsg = { ok: false, text: res.detail };
			}
		} catch (e) {
			insertMsg = {
				ok: false,
				text: `Encode failed: ${e instanceof Error ? e.message : String(e)}`,
			};
		} finally {
			insertBusy = false;
		}
	}
</script>

<section class="mb-5">
	<Field.Root
		label="Rows to insert"
		description={`A JSON array of objects whose keys match the schema, for example ${EXAMPLE}.`}
	>
		{#snippet children(control)}
			<Textarea
				{...control}
				class="min-h-18 resize-y font-mono text-[0.8125rem]"
				bind:value={insertJson}
			/>
		{/snippet}
	</Field.Root>
	<div class="mt-1.5 flex flex-wrap items-center gap-2.5">
		<Button size="sm" disabled={insertBusy || !insertJson.trim()} onclick={runInsert}>
			{insertBusy ? '…' : writeKey.pending(insertJson) ? 'Retry' : 'Insert'}
		</Button>
		{#if insertMsg}
			<Alert.Root
				live={insertMsg.ok ? 'polite' : 'assertive'}
				variant={insertMsg.ok ? 'success' : 'destructive'}
				size="sm"
				class="w-auto text-[0.8125rem]"
			>
				<Alert.Title>{insertMsg.text}</Alert.Title>
			</Alert.Root>
		{/if}
	</div>
</section>
