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
	import { missingFieldsHint } from '#lib/form-hint.ts';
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

	function fail(verb: string, ns: string, status: number, detail: string): void {
		if (status === 401) message = { ok: false, text: `Sign in to ${verb} a table.` };
		else if (status === 403)
			message = {
				ok: false,
				text: `Denied: ${verb === 'create' ? 'creating' : 'declaring'} in ${ns} needs create access (can_create_table).`,
			};
		else if (status === 0 && verb === 'create')
			message = {
				ok: false,
				text: `Not confirmed: the catalog did not answer, so the table may have been created. Creating again sends the same request, which the catalog applies once. (${detail})`,
			};
		else if (status === 0)
			message = {
				ok: false,
				text: `The catalog could not be reached, so the ${verb} was not made.`,
			};
		else message = { ok: false, text: detail };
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
					text: `declared ${ns}$${name}${res.data.location ? ` @ ${res.data.location}` : ''} — no data yet. ${DECLARE_ONLY_NOTE}`,
				};
				clear();
				onclose();
				await onchanged?.();
			} else fail('declare', ns, res.status, res.detail);
		} catch (err) {
			message = { ok: false, text: `declare response drifted from the contract: ${String(err)}` };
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
			if (res.ok) {
				message = {
					ok: true,
					text: `Created ${ns}$${name} with ${rows.length} row${rows.length === 1 ? '' : 's'}.`,
				};
				clear();
				onclose();
				// `declareTable` refreshes the table lists itself; `createTableWithRows` does not.
				tablesChanged(`${ns}$${name}`);
				await onchanged?.();
			} else fail('create', ns, res.status, res.detail);
		} catch (e) {
			message = { ok: false, text: `Encode failed: ${e instanceof Error ? e.message : String(e)}` };
		} finally {
			busy = false;
		}
	}

	function submit(): void {
		if (hasRows) void runCreateWithRows();
		else void runDeclare();
	}

	function onOpenChange(next: boolean): void {
		if (!next) onclose();
	}

	const FIELD = 'font-mono text-sm';
</script>

<Dialog.Root {open} {onOpenChange}>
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
				<!-- `Select` takes no id that a label could name, so `ariaLabel` names it. -->
				<div class="flex flex-col gap-1.5">
					<span class="text-foreground text-xs" aria-hidden="true">Namespace</span>
					<Select
						bind:value={() => declNs, (next) => (chosenNs = next)}
						ariaLabel="Namespace"
						placeholder="Choose a namespace"
						options={namespaces.map((ns) => ({ value: ns, label: catalogPath(ns) }))}
					/>
					{#if partial}
						<p class="text-muted-foreground text-xs">
							An empty namespace inside another one is not listed: declare its first table on its
							own page.
						</p>
					{/if}
				</div>
				<Field.Root label="Table name">
					{#snippet children(control)}
						<Input {...control} class={FIELD} bind:value={declName} placeholder="pages" />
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
				<Button variant="ghost" type="button" onclick={onclose}>Cancel</Button>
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
