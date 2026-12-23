<script lang="ts">
	// The dialog that adds a table. Without rows it declares the table, which reserves the name and writes nothing;
	// with rows it creates it, whether or not the name was declared before. Rows cannot be appended to a table that is
	// only declared: the catalog answers 404.
	//
	// Keep it mounted while it is closed, so that what was typed and the last outcome are kept.
	import { Button } from '@ui-kit/core/button';
	import { Input } from '@ui-kit/core/input';
	import { Textarea } from '@ui-kit/core/textarea';
	import { Dialog } from '@ui-kit/core/dialog';
	import * as Alert from '@ui-kit/core/alert';
	import * as Field from '@ui-kit/core/field';
	import { Select } from '@ui-kit/core/select';
	import { catalogPath } from '#lib/catalog-trail.ts';
	import { childId } from '#lib/api/identifiers.ts';
	import type { ApiFailure } from '#lib/api/client.ts';
	import { missingFieldsHint } from '#lib/form-hint.ts';
	import { plural } from '#lib/plural.ts';
	import { unlessBusy } from '#lib/unless-busy.ts';
	import { writeFailed } from '#lib/write-failed.ts';
	import { createTableWithRows } from './catalog';
	import { parseJsonRows, rowsToArrow } from './json-rows';
	import { declareTable, tablesChanged } from './remote/catalog.api';
	import { WriteKey } from './write-key.svelte';

	let {
		open,
		namespaces,
		partial = false,
		onclose,
		onchanged,
	}: {
		open: boolean;
		/** The namespaces to choose from, by id. */
		namespaces: readonly string[];
		/** Whether a namespace that lies in another one and holds no table is missing from them. */
		partial?: boolean;
		onclose: () => void;
		/** After a table was added, for a caller that holds a copy of its list. */
		onchanged?: () => Promise<void>;
	} = $props();

	const DECLARE_ONLY_NOTE =
		'Left empty, this reserves the name and writes no data: the table has no version and no schema until its first write, and appending rows to it is refused. Its page, or this form with the same namespace and name, lands that first version.';

	let chosenNs = $state('');
	const declNs = $derived(chosenNs || (namespaces.length === 1 ? (namespaces[0] ?? '') : ''));
	let declName = $state('');

	let declRows = $state(''); // a JSON array of row objects
	// A retry of a create that got no answer sends the same key, so the catalog creates the table once.
	const createKey = new WriteKey();
	let busy = $state(false);
	let message = $state<{ ok: boolean; text: string } | null>(null);
	/** Why `rows` cannot be sent; shown until they are changed. */
	let rowsProblem = $state<{ rows: string; text: string } | null>(null);
	const rowsError = $derived(rowsProblem?.rows === declRows ? rowsProblem.text : '');
	const hasRows = $derived(declRows.trim().length > 0);
	const hint = $derived(
		missingFieldsHint(hasRows ? 'Creating' : 'Declaring', [
			['a namespace', declNs],
			['a table name', declName],
		]),
	);

	function fail(ns: string, failure: ApiFailure, repeatable: boolean): void {
		message = {
			ok: false,
			text: writeFailed(failure, {
				act: `add a table to ${catalogPath(ns)}`,
				maybe: 'the table may have been added',
				rule: 'that needs the right to create tables in it',
				taken: `${catalogPath(ns)} already has a table of that name.`,
				repeatable,
			}),
		};
	}

	function clear(): void {
		chosenNs = '';
		declName = '';
		declRows = '';
	}

	async function runDeclare(): Promise<void> {
		const ns = declNs;
		const name = declName.trim();
		if (busy || !ns || !name) return;
		busy = true;
		message = null;
		try {
			const res = await declareTable({ namespace: ns, name });
			if (res.ok) {
				message = {
					ok: true,
					text: `Declared ${catalogPath(childId(ns, name))}. The name is taken and the table holds no data yet: its first rows make its first version, on its page or here.`,
				};
				clear();
				onclose();
				await onchanged?.();
			} else fail(ns, res, false);
		} finally {
			busy = false;
		}
	}

	async function runCreateWithRows(): Promise<void> {
		const ns = declNs;
		const name = declName.trim();
		if (busy || !ns || !name) return;
		const parsed = parseJsonRows(declRows);
		if (!parsed.ok) {
			rowsProblem = { rows: declRows, text: `These rows cannot be read: ${parsed.reason}` };
			return;
		}
		rowsProblem = null;
		const rows = parsed.rows;
		busy = true;
		message = null;
		try {
			// The schema inferred here becomes the table's.
			const arrow = rowsToArrow(rows);
			const res = await createTableWithRows({
				table: `${ns}$${name}`,
				arrow,
				key: createKey.take(JSON.stringify([ns, name, declRows])),
			});
			createKey.settle(res);
			tablesChanged(`${ns}$${name}`);
			if (res.ok) {
				message = {
					ok: true,
					text: `Created ${catalogPath(childId(ns, name))} with ${plural(rows.length, 'row')}.`,
				};
				clear();
				onclose();
				await onchanged?.();
			} else fail(ns, res, true);
		} catch (e) {
			message = {
				ok: false,
				text: `These rows could not be sent: ${e instanceof Error ? e.message : String(e)}`,
			};
		} finally {
			busy = false;
		}
	}

	function submit(): void {
		if (hasRows) void runCreateWithRows();
		else void runDeclare();
	}
</script>

<Dialog.Root
	bind:open={
		() => open,
		unlessBusy(
			() => busy,
			(next) => {
				if (!next) onclose();
			},
		)
	}
>
	<Dialog.Content class="max-w-2xl">
		<Dialog.Title>Declare table</Dialog.Title>
		<Dialog.Description>
			{hasRows
				? 'The rows are encoded to Arrow and become the schema and first version of this table.'
				: DECLARE_ONLY_NOTE}
		</Dialog.Description>
		<form
			class="flex flex-col gap-4"
			aria-label="Declare table"
			onsubmit={(e) => {
				e.preventDefault();
				submit();
			}}
		>
			<Field.Group>
				<Field.Root
					label="Namespace"
					{...partial
						? {
								description:
									'An empty namespace inside another one is not listed: declare its first table on its own page.',
							}
						: {}}
				>
					{#snippet children({ id })}
						<Select
							{id}
							bind:value={() => declNs, (next) => (chosenNs = next)}
							ariaLabel="Namespace"
							placeholder="Choose a namespace"
							options={namespaces.map((ns) => ({ value: ns, label: catalogPath(ns) }))}
						/>
					{/snippet}
				</Field.Root>
				<Field.Root label="Table name">
					{#snippet children(control)}
						<Input {...control} bind:value={declName} placeholder="pages" />
					{/snippet}
				</Field.Root>
			</Field.Group>
			<Field.Root
				label="Initial rows"
				description="Optional. A JSON list of rows; given, the table is created with them."
				error={rowsError}
			>
				{#snippet children(control)}
					<Textarea
						{...control}
						class="min-h-20 resize-y font-mono text-sm"
						bind:value={declRows}
						placeholder={'[{ "id": 1, "name": "a" }]'}
					/>
				{/snippet}
			</Field.Root>
			{#if message && !message.ok}
				<Alert.Root live="assertive" variant="destructive" size="sm" class="text-sm"
					><Alert.Title>{message.text}</Alert.Title></Alert.Root
				>
			{/if}
			<div class="flex flex-wrap items-center justify-end gap-2">
				{#if hint}<span class="text-muted-foreground mr-auto text-sm" id="declare-hint">{hint}</span
					>{/if}
				<Button variant="ghost" type="button" disabled={busy} onclick={onclose}>Cancel</Button>
				<Button
					type="submit"
					disabled={busy || hint !== null}
					aria-describedby={hint ? 'declare-hint' : undefined}
				>
					{busy ? 'Working…' : hasRows ? 'Create with rows' : 'Declare'}
				</Button>
			</div>
		</form>
	</Dialog.Content>
</Dialog.Root>
{#if message?.ok}
	<Alert.Root variant="success" size="sm" class="mb-3 text-sm"
		><Alert.Title>{message.text}</Alert.Title></Alert.Root
	>
{/if}
