<script lang="ts">
	// #74 schema evolution, behind the table's Settings menu: add a column (a name and a SQL expression), rename,
	// change the type of, or drop a column. Every change writes a new version and needs write access; the catalog's
	// refusal is shown as it says it. A drop asks for the column's name, typed.
	//
	// BACKFILL IS STATED, NOT OFFERED. `alter_table_backfill_columns` is one of the six ops the pinned native `dir`
	// backend stubs — a 501 for every caller on every table, never a wrong argument or a missing grant. The control
	// stays on screen carrying its reason (#143: show disabled, never hide), and the work itself is done by the
	// "Update or delete rows" setting, which SETs an existing column to a SQL expression under an optional
	// predicate. See `./unavailable`.
	//
	// A rename or a type change is edited in its own row: Escape, or the named cancel button, leaves it with
	// nothing written and puts focus back on the control that opened it.
	import * as Alert from '@riksarkivet/ui/alert';
	import { Button } from '@riksarkivet/ui/button';
	import { ConfirmByName } from '@riksarkivet/ui/confirm-by-name';
	import * as Field from '@riksarkivet/ui/field';
	import { GatedAction } from '@riksarkivet/ui/gated-action';
	import { Input } from '@riksarkivet/ui/input';
	import { Select } from '@riksarkivet/ui/select';
	import * as Table from '@riksarkivet/ui/table';
	import { ArrowDownToLine, Check, Pencil, Replace, Trash2, X } from '@lucide/svelte';
	import { tick } from 'svelte';
	import { RETYPE_TYPES } from '../catalog';
	import { addColumn, dropColumn, renameColumn, retypeColumn } from '../remote/catalog.api';
	import { typeName, type SchemaField } from './type-name';
	import { BACKFILL_UNAVAILABLE } from './unavailable';

	let {
		table,
		fields,
		onchanged,
	}: { table: string; fields: SchemaField[]; onchanged: () => Promise<void> } = $props();

	let busy = $state(false);
	let error = $state<string | null>(null);
	let addName = $state('');
	let addExpr = $state('');
	/** The column whose row is being edited, and how. */
	let editing = $state<{ column: string; kind: 'rename' | 'retype' } | null>(null);
	let renameTo = $state('');
	let retypeTo = $state('');
	let dropping = $state<string | null>(null);
	let dropOpen = $state(false);
	let dropError = $state<string | null>(null);
	let rowsEl = $state<HTMLElement | null>(null);

	function refusal(status: number, detail: string): string {
		if (status === 401) return 'Sign in to change the schema.';
		if (status === 403)
			return 'You may not change this table’s schema: that needs write access to it.';
		return detail;
	}

	/** Focus the control that opened a row's editor, once the row shows it again. */
	async function focusOpener(column: string, kind: 'rename' | 'retype'): Promise<void> {
		await tick();
		const opener = [
			...(rowsEl?.querySelectorAll<HTMLElement>(`[data-opens="${kind}"]`) ?? []),
		].find((el) => el.dataset.column === column);
		opener?.focus();
	}

	function open(column: string, kind: 'rename' | 'retype'): void {
		editing = { column, kind };
		renameTo = '';
		retypeTo = '';
		error = null;
	}

	function cancel(): void {
		const was = editing;
		editing = null;
		if (was) void focusOpener(was.column, was.kind);
	}

	/** One Escape for a row's editor: it cancels from the field, the select or either button, and returns focus
	 *  to the control that opened the editor. */
	function escapeCancels(form: HTMLElement): () => void {
		const onkey = (event: KeyboardEvent): void => {
			if (event.key !== 'Escape') return;
			event.preventDefault();
			event.stopPropagation();
			cancel();
		};
		form.addEventListener('keydown', onkey);
		return () => form.removeEventListener('keydown', onkey);
	}

	async function run(
		write: () => Promise<{ ok: boolean; status?: number; detail?: string }>,
	): Promise<boolean> {
		if (busy) return false;
		busy = true;
		error = null;
		try {
			const res = await write();
			if (res.ok) {
				await onchanged();
				return true;
			}
			error = refusal(res.status ?? 0, res.detail ?? '');
			return false;
		} finally {
			busy = false;
		}
	}

	async function runAdd(): Promise<void> {
		const name = addName.trim();
		const expression = addExpr.trim();
		if (!name || !expression) return;
		if (await run(() => addColumn({ table, name, expression }))) {
			addName = '';
			addExpr = '';
		}
	}

	async function runRename(): Promise<void> {
		const from = editing?.column;
		const to = renameTo.trim();
		if (!from || !to) return;
		if (await run(() => renameColumn({ table, path: from, rename: to }))) editing = null;
	}

	async function runRetype(): Promise<void> {
		const path = editing?.column;
		if (!path || !retypeTo) return;
		if (await run(() => retypeColumn({ table, path, type: retypeTo }))) editing = null;
	}

	async function runDrop(): Promise<void> {
		const name = dropping;
		if (busy || name === null) return;
		busy = true;
		dropError = null;
		try {
			const res = await dropColumn({ table, name });
			if (res.ok) {
				dropOpen = false;
				dropping = null;
				await onchanged();
			} else dropError = refusal(res.status, res.detail);
		} finally {
			busy = false;
		}
	}
</script>

<div class="flex flex-col gap-6">
	{#if fields.length === 0}
		<p class="text-muted-foreground text-[0.8125rem]">
			The schema of this table could not be read.
		</p>
	{:else}
		<div bind:this={rowsEl}>
			<Table.Root aria-label="Columns of {table}">
				<Table.Header>
					<Table.Row>
						<Table.Head>Column</Table.Head>
						<Table.Head>Type</Table.Head>
						<Table.Head><span class="sr-only">Changes</span></Table.Head>
					</Table.Row>
				</Table.Header>
				<Table.Body>
					{#each fields as f (f.name)}
						<Table.Row>
							<Table.Cell class="font-mono whitespace-normal [overflow-wrap:anywhere]"
								>{f.name}</Table.Cell
							>
							<Table.Cell class="font-mono whitespace-normal [overflow-wrap:anywhere]"
								>{typeName(f.type)}</Table.Cell
							>
							<Table.Cell class="text-right">
								{#if editing?.column === f.name}
									<form
										class="inline-flex flex-wrap items-center justify-end gap-1"
										{@attach escapeCancels}
										onsubmit={(event) => {
											event.preventDefault();
											void (editing?.kind === 'rename' ? runRename() : runRetype());
										}}
									>
										{#if editing.kind === 'rename'}
											<!-- svelte-ignore a11y_autofocus -->
											<Input
												class="h-7 w-40 font-mono text-[0.8125rem]"
												bind:value={renameTo}
												aria-label="New name for {f.name}"
												autofocus
											/>
										{:else}
											<Select
												bind:value={retypeTo}
												ariaLabel="New type for {f.name}"
												placeholder="Pick a type"
												options={RETYPE_TYPES.map((t) => ({ value: t, label: t }))}
											/>
										{/if}
										<Button
											type="submit"
											variant="ghost"
											size="icon-xs"
											aria-label={editing.kind === 'rename'
												? `Save the new name of ${f.name}`
												: `Save the new type of ${f.name}`}
											disabled={busy || (editing.kind === 'rename' ? !renameTo.trim() : !retypeTo)}
											><Check aria-hidden="true" /></Button
										>
										<Button
											type="button"
											variant="ghost"
											size="icon-xs"
											aria-label={editing.kind === 'rename'
												? `Cancel renaming ${f.name}`
												: `Cancel changing the type of ${f.name}`}
											onclick={cancel}><X aria-hidden="true" /></Button
										>
									</form>
								{:else}
									<div class="inline-flex flex-wrap items-center justify-end">
										<Button
											variant="ghost"
											size="icon-xs"
											aria-label="Rename {f.name}"
											data-opens="rename"
											data-column={f.name}
											disabled={busy}
											onclick={() => open(f.name, 'rename')}><Pencil aria-hidden="true" /></Button
										>
										<Button
											variant="ghost"
											size="icon-xs"
											aria-label="Change the type of {f.name}"
											data-opens="retype"
											data-column={f.name}
											disabled={busy}
											onclick={() => open(f.name, 'retype')}><Replace aria-hidden="true" /></Button
										>
										<!-- Never `allowed`, and never natively `disabled`: GatedAction needs the control to keep
										     receiving hover and focus, or the reason it carries can never be read. -->
										<GatedAction
											allowed={false}
											action="Backfill column"
											reason={BACKFILL_UNAVAILABLE}
										>
											<Button variant="ghost" size="icon-xs" aria-label="Backfill {f.name}"
												><ArrowDownToLine aria-hidden="true" /></Button
											>
										</GatedAction>
										<Button
											variant="ghost"
											size="icon-xs"
											aria-label="Drop {f.name}"
											disabled={busy}
											onclick={() => {
												dropping = f.name;
												dropError = null;
												dropOpen = true;
											}}><Trash2 aria-hidden="true" /></Button
										>
									</div>
								{/if}
							</Table.Cell>
						</Table.Row>
					{/each}
				</Table.Body>
			</Table.Root>
		</div>
	{/if}

	{#if error}
		<Alert.Root live="assertive" variant="destructive" size="sm"
			><Alert.Title>{error}</Alert.Title></Alert.Root
		>
	{/if}

	<!-- #74 add a SQL-expression column (e.g. price * 2, cast(null as int)). -->
	<form
		class="flex flex-col gap-3"
		onsubmit={(event) => {
			event.preventDefault();
			void runAdd();
		}}
	>
		<Field.Set>
			<Field.Legend>Add a column</Field.Legend>
			<Field.Group>
				<Field.Root label="Column name">
					{#snippet children(control)}
						<Input {...control} class="font-mono" autocomplete="off" bind:value={addName} />
					{/snippet}
				</Field.Root>
				<Field.Root
					label="Value"
					description="A SQL expression each row's value is computed from, e.g. cast(null as int)."
				>
					{#snippet children(control)}
						<Input {...control} class="font-mono" autocomplete="off" bind:value={addExpr} />
					{/snippet}
				</Field.Root>
			</Field.Group>
		</Field.Set>
		<Button
			type="submit"
			size="sm"
			class="self-start"
			disabled={busy || !addName.trim() || !addExpr.trim()}
		>
			Add column
		</Button>
	</form>
</div>

<ConfirmByName
	bind:open={dropOpen}
	title="Drop column {dropping ?? ''}"
	name={dropping ?? ''}
	actionLabel="Drop column"
	{busy}
	error={dropError}
	onconfirm={runDrop}
>
	A new version of the table is written without the column: its data is gone from that version on.
	Earlier versions keep it until they are cleaned up.
</ConfirmByName>
