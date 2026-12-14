<script lang="ts">
	// The tables registry's #85 declare form, and its second half. Declaring reserves an id and writes no
	// bytes, and the append door (`insertRows`) opens the table's dataset to coerce a batch, so it 404s
	// for a table that has none yet. The rows field sends the same submit through the catalog's create
	// door instead, which lands the first data version into a declared-only table's already-reserved
	// location — so declare and fill are two visits to one form rather than a dead end. This is the ONLY
	// surface where that can live: a declared-only table has no dataset to describe, so its detail page
	// is not reachable.
	//
	// Mounted with the registry and opened as a dialog from its header's button, so the draft and the
	// last outcome survive closing it.
	import { Button } from '@riksarkivet/ui/button';
	import { Input } from '@riksarkivet/ui/input';
	import { Textarea } from '@riksarkivet/ui/textarea';
	import { Dialog } from '@riksarkivet/ui/dialog';
	import * as Alert from '@riksarkivet/ui/alert';
	import * as Field from '@riksarkivet/ui/field';
	import { missingFieldsHint } from '#lib/form-hint.ts';
	import { createTableWithRows } from './catalog';
	import { parseJsonRows, rowsToArrow } from './json-rows';
	import { declareTable, fetchTables } from './remote/catalog.api';
	import { WriteKey } from './write-key.svelte';

	let {
		open,
		onclose,
		onchanged,
	}: {
		open: boolean;
		/** The dialog closes: Escape, a click outside it, Cancel, or a write that succeeded. */
		onclose: () => void;
		/** Read the registry again: the write added a table. */
		onchanged: () => Promise<void>;
	} = $props();

	// What a BARE declare leaves behind, said where the user decides to make one — the dead end was
	// not only missing a door, it was silent about being a dead end.
	const DECLARE_ONLY_NOTE =
		'Left empty, this reserves the name and writes no data: the table has no version and no schema until its first write, and appending rows to it is refused. Its page, or this form with the same namespace and name, lands that first version.';

	let declNs = $state('');
	let declName = $state('');
	let declLocation = $state(''); // optional — empty means the catalog picks the location
	let declRows = $state(''); // optional — a JSON array of row objects turns this into a create
	// Kept while an unanswered create of the same table and rows is retried, so the catalog creates it once (LH-577).
	const createKey = new WriteKey();
	let busy = $state(false);
	let message = $state<{ ok: boolean; text: string } | null>(null);
	/** Why the rows typed cannot be sent, shown on their field for as long as they are the rows typed. */
	let rowsProblem = $state<{ rows: string; text: string } | null>(null);
	const rowsError = $derived(rowsProblem?.rows === declRows ? rowsProblem.text : '');
	const hasRows = $derived(declRows.trim().length > 0);
	const hint = $derived(
		missingFieldsHint(hasRows ? 'Creating' : 'Declaring', [
			['a namespace', declNs],
			['a table name', declName],
		]),
	);

	/** The refusal wording both submit paths share — one denial, worded once. */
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
		declNs = '';
		declName = '';
		declLocation = '';
		declRows = '';
	}

	async function runDeclare(): Promise<void> {
		const ns = declNs.trim();
		const name = declName.trim();
		if (busy || !ns || !name) return;
		busy = true;
		message = null;
		try {
			const res = await declareTable({
				namespace: ns,
				name,
				location: declLocation.trim() || undefined,
			});
			if (res.ok) {
				message = {
					ok: true,
					// The reservation is real but EMPTY, and saying only "declared" is what sent people to a
					// 404 detail page next. State what exists and what does not.
					text: `declared ${ns}$${name}${res.data.location ? ` @ ${res.data.location}` : ''} — no data yet. ${DECLARE_ONLY_NOTE}`,
				};
				clear();
				onclose();
				await onchanged(); // pull the declared table into the registry
			} else fail('declare', ns, res.status, res.detail);
		} catch (err) {
			// the parse boundary throws on a wire-contract drift — surface it, never render from a lie
			message = { ok: false, text: `declare response drifted from the contract: ${String(err)}` };
		} finally {
			busy = false;
		}
	}

	/** The first write: create the table FROM the typed rows. Serves a brand-new id and a previously
	 *  declared one identically — the catalog lands the first data version into whichever location the
	 *  id already holds, which is why `location` is not sent here and is ignored when rows are given. */
	async function runCreateWithRows(): Promise<void> {
		const ns = declNs.trim();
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
			// Browser-side Arrow-IPC encode: the inferred schema BECOMES the table's schema on a create,
			// so whole numbers are written as integers (`rowsToArrow`).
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
				// EXPLICIT refresh, unlike the declare path. `declareTable` is a command that single-flights
				// `fetchTables().refresh()`; this write is a keep-bytes catalog door route, so nothing
				// invalidates the read for it, and a re-read alone would answer from the cached list until
				// something else advanced the live cursor. (Caught by the e2e, which was flaky exactly as
				// often as the cursor ticked.)
				await fetchTables().refresh();
				await onchanged();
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

	/** Closing the dialog (Escape, outside click, Cancel) keeps the draft; the outcome stays on the page. */
	function onOpenChange(next: boolean): void {
		if (!next) onclose();
	}

	const FIELD = 'font-mono text-sm';
</script>

<!-- #85 the browser-shaped create, in a dialog: it handles Escape once and hands the focus back to the
     toggle that opened it. Empty rows → declare (JSON, no Arrow): the name is reserved and nothing is
     written. Rows → create: the browser encodes them to Arrow IPC and the catalog lands the table's
     first data version, whether or not the name was declared earlier. -->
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
				<Field.Root label="Namespace" description="The warehouse, then the namespace: acme$raw.">
					{#snippet children(control)}
						<Input {...control} class={FIELD} bind:value={declNs} placeholder="acme$raw" />
					{/snippet}
				</Field.Root>
				<Field.Root label="Table name">
					{#snippet children(control)}
						<Input {...control} class={FIELD} bind:value={declName} placeholder="pages" />
					{/snippet}
				</Field.Root>
			</Field.Group>
			<Field.Root
				label="Location"
				description={hasRows
					? 'Not used when rows are given: the table is created where its name already points.'
					: 'Optional. Left empty, the catalog picks it.'}
			>
				{#snippet children(control)}
					<Input
						{...control}
						class={FIELD}
						bind:value={declLocation}
						placeholder="s3://bucket/path"
						disabled={hasRows}
					/>
				{/snippet}
			</Field.Root>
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
