<script lang="ts">
	// #85 danger zone — rename (navigates to the renamed id), drop + deregister behind an
	// AlertDialog confirm (NamespaceRegistry's pattern, incl. the always-close-in-finally fix).
	// The dialog travels WITH this section: its open/action state is this workflow's own.
	//
	// Split out of TableDetail.svelte (#98). Mounted under the parent's `{#key table}`, so the
	// instance never survives a navigation — an armed confirm dies with it. No `onchanged` prop:
	// every success here leaves the page (the id no longer names this table).
	import { AlertDialog } from '@riksarkivet/ui/alert-dialog';
	import { Button, buttonVariants } from '@riksarkivet/ui/button';
	import { Input } from '@riksarkivet/ui/input';
	import { namespacePrefix, warehouseOf } from '#lib/api/identifiers.ts';
	import { projectHref, tableHref, warehouseHref, type Scope } from '#lib/scope.ts';
	import { Trash2 } from '@lucide/svelte';
	import { goto } from '$app/navigation';
	import { deregisterTable, dropTable, renameTable } from '../remote/catalog.api';
	import { dropRecoveryText } from '../drop-recovery';
	import { DropRecoveryRead } from '../drop-recovery-read.svelte.ts';
	import { parentNamespace } from '#lib/api/identifiers.ts';
	import { gateOf, judge } from '#lib/remote/my-permissions.svelte.ts';
	import WriteGateNote from '#lib/people/WriteGateNote.svelte';

	let { table, scope }: { table: string; scope: Scope } = $props();

	// Each control renders only where the reader's own verdict allows it, the table's and its
	// namespace's asked in one batch self-view: a rename drops the table here and creates it again in
	// the same namespace, a deregister and a drop are the table's modifier's.
	const namespace = $derived(parentNamespace(table));
	$effect(() => {
		judge([
			{ kind: 'table', id: table, relations: ['can_drop', 'can_deregister'] },
			{ kind: 'namespace', id: namespace, relations: ['can_create_table'] },
		]);
	});
	const renameGate = $derived.by(() => {
		const own = gateOf('table', table, ['can_drop']);
		return own.state === 'allowed' ? gateOf('namespace', namespace, ['can_create_table']) : own;
	});
	const deregisterGate = $derived(gateOf('table', table, ['can_deregister']));
	const dropGate = $derived(gateOf('table', table, ['can_drop']));
	const anyAllowed = $derived(
		[renameGate, deregisterGate, dropGate].some((g) => g.state === 'allowed'),
	);

	let renameTableTo = $state('');
	let dangerBusy = $state(false);
	let dangerError = $state<string | null>(null);
	let dangerOpen = $state(false);
	let dangerAction = $state<'drop' | 'deregister' | null>(null);
	// The `<ns>$` prefix the renamed table keeps — this form renames within the table's own namespace.
	const nsPrefix = $derived(namespacePrefix(table));

	// What this drop would leave recoverable, read from the table's warehouse when the dialog opens.
	const recovery = new DropRecoveryRead();

	function openDanger(action: 'drop' | 'deregister'): void {
		dangerAction = action;
		dangerError = null;
		dangerOpen = true;
		if (action === 'drop') {
			void recovery.load(table);
		}
	}

	function dangerFail(action: string, status: number, detail: string): void {
		if (status === 401) dangerError = `Sign in — ${action} is a per-user action.`;
		else if (status === 403)
			dangerError =
				action === 'deregister'
					? 'Denied: deregistering needs the modifier rung (can_deregister).'
					: `Denied: ${action} needs the modifier rung (can_drop).`;
		else if (status === 0) dangerError = `Catalog unreachable — the ${action} was not applied.`;
		else dangerError = detail;
	}

	async function confirmDanger(): Promise<void> {
		const action = dangerAction;
		if (action === null || dangerBusy) return;
		dangerBusy = true;
		dangerError = null;
		try {
			const res = action === 'drop' ? await dropTable({ table }) : await deregisterTable({ table });
			if (res.ok) {
				// the id no longer names a table — back to the table's project, or to the estate's own warehouse
				const back =
					scope === null
						? warehouseHref(null, warehouseOf(table))
						: `${projectHref(scope)}?tab=tables`;
				// eslint-disable-next-line svelte/no-navigation-without-resolve -- an href #lib/scope.ts resolved
				await goto(back);
			} else {
				dangerFail(action, res.status, res.detail);
			}
		} catch (err) {
			// the parse boundary throws on a wire-contract drift — surface it, never render from a lie
			dangerError = `${action} response drifted from the contract: ${String(err)}`;
		} finally {
			// ALWAYS close + disarm: bits-ui's AlertDialog.Action does not auto-close, so leaving the dialog
			// open would keep the destructive action armed for a second, confirm-free fire (audit: major).
			dangerBusy = false;
			dangerOpen = false;
			dangerAction = null;
		}
	}

	async function runRenameTable(): Promise<void> {
		const to = renameTableTo.trim();
		if (dangerBusy || !to) return;
		dangerBusy = true;
		dangerError = null;
		const newId = `${nsPrefix}${to}`;
		try {
			const res = await renameTable({ table, newName: to });
			if (res.ok) {
				renameTableTo = '';
				// the old id no longer exists — follow the table to its renamed detail page
				// eslint-disable-next-line svelte/no-navigation-without-resolve -- an href #lib/scope.ts resolved
				await goto(tableHref(scope, newId));
			} else if (res.status === 409) {
				dangerError = `Denied: a table named ${newId} already exists.`;
			} else {
				dangerFail('rename', res.status, res.detail);
			}
		} catch (err) {
			dangerError = `rename response drifted from the contract: ${String(err)}`;
		} finally {
			dangerBusy = false;
		}
	}
</script>

<section class="dangerzone">
	<h2>Danger zone</h2>
	<WriteGateNote gates={[renameGate, deregisterGate, dropGate]} />
	{#if renameGate.state === 'allowed'}
		<form
			class="row"
			onsubmit={(e) => {
				e.preventDefault();
				runRenameTable();
			}}
		>
			<Input
				class="h-7 w-56 font-mono text-xs"
				bind:value={renameTableTo}
				placeholder="new table name"
				aria-label="Rename table to"
			/>
			<Button size="sm" type="submit" disabled={dangerBusy || !renameTableTo.trim()}>Rename</Button>
		</form>
		<p class="mut">
			Rename relocates the table within its namespace and navigates to the new id (owner-gated:
			can_drop on the source + can_create_table on the destination).
		</p>
	{/if}
	{#if deregisterGate.state === 'allowed' || dropGate.state === 'allowed'}
		<div class="row">
			{#if deregisterGate.state === 'allowed'}
				<Button
					variant="destructive"
					size="sm"
					disabled={dangerBusy}
					onclick={() => openDanger('deregister')}
				>
					Deregister
				</Button>
			{/if}
			{#if dropGate.state === 'allowed'}
				<Button
					variant="destructive"
					size="sm"
					disabled={dangerBusy}
					onclick={() => openDanger('drop')}
				>
					<Trash2 size={12} /> Drop table
				</Button>
			{/if}
		</div>
		<p class="mut">
			Deregister detaches the table from the catalog (data stays on storage); drop deletes it, and
			its warehouse decides for how long it stays recoverable.
		</p>
	{/if}
	{#if !anyAllowed && [renameGate, deregisterGate, dropGate].every((g) => g.state === 'refused')}
		<p class="mut" data-testid="danger-none">
			You may not rename, deregister or drop this table: that is its modifier's.
		</p>
	{/if}
	{#if dangerError}<p class="error">{dangerError}</p>{/if}
</section>

<AlertDialog.Root bind:open={dangerOpen}>
	<AlertDialog.Content>
		<AlertDialog.Title>
			{dangerAction === 'deregister' ? 'Deregister' : 'Drop'} table {table}
		</AlertDialog.Title>
		<AlertDialog.Description>
			{#if dangerAction === 'deregister'}
				This detaches <span class="mono">{table}</span> from the catalog (owner-gated: can_deregister).
				The data stays on storage, but the catalog forgets the id and its grants are revoked.
			{:else}
				This drops <span class="mono">{table}</span> with every version, tag and branch
				(owner-gated: can_drop):
				{#if recovery.current}{dropRecoveryText(recovery.current)}.{:else}reading how long it stays
					recoverable…{/if}
			{/if}
		</AlertDialog.Description>
		<div class="dialog-actions">
			<AlertDialog.Cancel disabled={dangerBusy}>Cancel</AlertDialog.Cancel>
			<AlertDialog.Action
				class={buttonVariants({ variant: 'destructive' })}
				disabled={dangerBusy}
				onclick={confirmDanger}
			>
				{dangerAction === 'deregister' ? 'Deregister' : 'Drop'}
			</AlertDialog.Action>
		</div>
	</AlertDialog.Content>
</AlertDialog.Root>

<style>
	section {
		margin-bottom: 22px;
	}
	h2 {
		font-size: 13px;
		text-transform: uppercase;
		letter-spacing: 0.06em;
		color: var(--muted-foreground);
		margin: 0 0 8px;
	}
	.mut {
		color: var(--muted-foreground);
		font-size: 12px;
	}
	.error {
		color: var(--destructive);
		font-size: 12px;
	}
	.row {
		display: flex;
		gap: 8px;
	}
	.dangerzone {
		border-top: 1px solid color-mix(in srgb, var(--destructive) 30%, var(--border));
		padding-top: 12px;
	}
	.dangerzone form {
		margin-bottom: 4px;
	}
	.dangerzone .row {
		margin: 8px 0 4px;
	}
	.dialog-actions {
		display: flex;
		justify-content: flex-end;
		gap: 8px;
	}
</style>
