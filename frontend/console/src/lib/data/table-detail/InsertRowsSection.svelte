<script lang="ts">
	// Appends rows typed as JSON to a table. Needs `can_write_data`.
	import * as Alert from '@ui-kit/core/alert';
	import { Button } from '@ui-kit/core/button';
	import * as Field from '@ui-kit/core/field';
	import { Textarea } from '@ui-kit/core/textarea';
	import { plural } from '#lib/plural.ts';
	import { formInPanel } from '#lib/settings/open-forms.ts';
	import { writeFailed } from '#lib/write-failed.ts';
	import { insertRows } from '../catalog';
	import { parseJsonRows, rowsToArrow } from '../json-rows';
	import { WriteKey } from '../write-key.svelte';

	let { table, onchanged }: { table: string; onchanged: () => Promise<void> } = $props();

	const EXAMPLE = '[{ "id": 1, "name": "a" }]';
	let insertJson = $state('');
	let insertBusy = $state(false);
	let insertMsg = $state<{ ok: boolean; text: string } | null>(null);
	formInPanel({ typed: () => insertJson.trim() !== '', busy: () => insertBusy });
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
					text: `Added ${plural(rows.length, 'row')}.`,
				};
				insertJson = '';
				await onchanged();
			} else {
				insertMsg = {
					ok: false,
					text: writeFailed(res, {
						act: 'add rows to this table',
						maybe: 'the rows may have been added',
						rule: 'that needs write access to it',
						repeatable: true,
					}),
				};
			}
		} catch (e) {
			insertMsg = {
				ok: false,
				text: `These rows could not be sent: ${e instanceof Error ? e.message : String(e)}`,
			};
		} finally {
			insertBusy = false;
		}
	}
</script>

<section class="mb-5">
	<Field.Root
		label="Rows to add"
		description={`A JSON array of objects whose keys match the schema, for example ${EXAMPLE}.`}
	>
		{#snippet children(control)}
			<Textarea {...control} class="min-h-18 resize-y font-mono text-sm" bind:value={insertJson} />
		{/snippet}
	</Field.Root>
	<div class="mt-1.5 flex flex-wrap items-center gap-2.5">
		<Button size="sm" disabled={insertBusy || !insertJson.trim()} onclick={runInsert}>
			{insertBusy ? 'Adding…' : writeKey.pending(insertJson) ? 'Try again' : 'Add rows'}
		</Button>
		{#if insertMsg}
			<Alert.Root
				live={insertMsg.ok ? 'polite' : 'assertive'}
				variant={insertMsg.ok ? 'success' : 'destructive'}
				size="sm"
				class="w-auto text-sm"
			>
				<Alert.Title>{insertMsg.text}</Alert.Title>
			</Alert.Root>
		{/if}
	</div>
</section>
