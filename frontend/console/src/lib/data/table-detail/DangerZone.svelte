<script lang="ts">
	// The settings that protect, rename, deregister and drop a table. While it is protected, the catalog refuses the other
	// three. A deregister, a drop and clearing the protection need the table's name typed. A rename, a deregister and a
	// drop leave the page, because its address no longer names the table.
	import { refusedAsProtected, type ApiFailure } from '#lib/api/client.ts';
	import { catalogPath } from '#lib/catalog-trail.ts';
	import { ConfirmByName } from '@ui-kit/core/confirm-by-name';
	import { onThisPage } from '#lib/this-page.ts';
	import { MODIFIERS_ONLY, writeFailed } from '#lib/write-failed.ts';
	import * as Alert from '@ui-kit/core/alert';
	import { Button } from '@ui-kit/core/button';
	import * as Field from '@ui-kit/core/field';
	import { GatedAction } from '@ui-kit/core/gated-action';
	import { Input } from '@ui-kit/core/input';
	import { toast } from '@ui-kit/core/toast';
	import {
		leafSegment,
		namespacePrefix,
		parentNamespace,
		parentNamespaceOrNull,
	} from '#lib/api/identifiers.ts';
	import { namespaceHref, tableHref, type Scope } from '#lib/scope.ts';
	import { Trash2 } from '@lucide/svelte';
	import { goto } from '$app/navigation';
	import { gatesFor } from '#lib/remote/my-permissions.svelte.ts';
	import { formInPanel } from '#lib/settings/open-forms.ts';
	import AfterADrop from '../AfterADrop.svelte';
	import ProtectedSwitch from '../ProtectedSwitch.svelte';
	import { ProtectionOf } from '../protection.svelte.ts';
	import { deregisterTable, dropTable, renameTable } from '../remote/catalog.api';
	import { fetchTableProtection, setTableProtection } from '../remote/table-health.api';
	import { sayDropped } from '../restore-dropped.ts';

	let { table, scope }: { table: string; scope: Scope } = $props();

	const gates = gatesFor(
		() => ({ kind: 'table', id: table }),
		['can_drop', 'can_deregister', 'can_set_protection'],
	);
	const above = gatesFor(() => {
		const namespace = parentNamespaceOrNull(table);
		return namespace === null ? null : { kind: 'namespace', id: namespace };
	}, ['can_create_table']);
	// A rename needs `can_drop` on the table and `can_create_table` on its namespace.
	const renameGate = $derived(
		gates.may('can_drop') ? above.of('can_create_table') : gates.of('can_drop'),
	);
	const deregisterGate = $derived(gates.of('can_deregister'));
	const dropGate = $derived(gates.of('can_drop'));
	const protectGate = $derived(gates.of('can_set_protection'));
	const all = $derived([protectGate, renameGate, deregisterGate, dropGate]);
	const anyAllowed = $derived(all.some((gate) => gate === 'allowed'));
	const protectionRead = $derived(anyAllowed ? fetchTableProtection(table) : null);
	const protection = new ProtectionOf(
		() => protectionRead,
		(protect) => setTableProtection({ table, protect }),
		{ kind: 'table', rule: MODIFIERS_ONLY },
	);
	const isProtected = $derived(protection.on);
	/** Said of what a protected table refuses. */
	const PROTECTED = 'The table is protected. Clear its protection first.';
	/** What must be typed to confirm. */
	const shortName = $derived(leafSegment(table));

	let renameTableTo = $state('');
	let dangerBusy = $state(false);
	let dangerError = $state<string | null>(null);
	let dangerOpen = $state(false);
	let dangerAction = $state<'drop' | 'deregister' | null>(null);
	const nsPrefix = $derived(namespacePrefix(table));
	formInPanel({ typed: () => renameTableTo.trim() !== '', busy: () => dangerBusy });

	function openDanger(action: 'drop' | 'deregister'): void {
		dangerAction = action;
		dangerError = null;
		dangerOpen = true;
	}

	const DONE = { drop: 'dropped', deregister: 'deregistered', rename: 'renamed' } as const;
	function failed(action: keyof typeof DONE, failure: ApiFailure): string {
		// Somebody protected it since this page read it.
		if (refusedAsProtected(failure)) protection.readAgain();
		return writeFailed(failure, {
			act: `${action} this table`,
			maybe: `it may have been ${DONE[action]}`,
			rule: MODIFIERS_ONLY,
			taken: 'Its namespace already has a table of that name.',
		});
	}

	async function confirmDanger(): Promise<void> {
		const action = dangerAction;
		if (action === null || dangerBusy) return;
		dangerBusy = true;
		dangerError = null;
		// The page may show another table by the time this is answered.
		const [id, from, stillHere] = [table, scope, onThisPage()];
		try {
			const res = await (action === 'drop' ? dropTable : deregisterTable)({ table: id });
			if (res.ok) {
				// Back must not open the page of a table that is gone.
				// eslint-disable-next-line svelte/no-navigation-without-resolve -- an href #lib/scope.ts resolved
				if (stillHere()) await goto(namespaceHref(from, parentNamespace(id)), { replace: true });
				if (action === 'drop')
					// The transaction is named `<table>$<its uuid>`.
					void sayDropped(
						{ kind: 'table', id, uuid: leafSegment(res.data.transaction_id ?? '') },
						from,
					);
				else
					toast.success(`Deregistered ${catalogPath(id)}`, {
						description: 'Its data stays where it is.',
					});
			} else dangerError = failed(action, res);
		} finally {
			// After a refusal the dialog stays open with the name still typed, to be tried again.
			dangerBusy = false;
		}
	}

	async function runRenameTable(): Promise<void> {
		const to = renameTableTo.trim();
		if (dangerBusy || !to) return;
		dangerBusy = true;
		dangerError = null;
		const renamed = tableHref(scope, `${nsPrefix}${to}`);
		const shortNameBefore = shortName;
		const stillHere = onThisPage();
		try {
			const res = await renameTable({ table, newName: to });
			if (res.ok) {
				renameTableTo = '';
				// eslint-disable-next-line svelte/no-navigation-without-resolve -- an href #lib/scope.ts resolved
				if (stillHere()) await goto(renamed, { replace: true });
				toast.success(`Renamed ${shortNameBefore} to ${to}`);
			} else dangerError = failed('rename', res);
		} finally {
			dangerBusy = false;
		}
	}
</script>

<section class="flex flex-col gap-6" data-testid="table-danger">
	{#if protectGate === 'allowed' || isProtected}
		<ProtectedSwitch
			{protection}
			kind="table"
			name={shortName}
			path={catalogPath(table)}
			stops="rename, deregister or drop"
			may={protectGate === 'allowed'}
		/>
	{/if}
	{#if renameGate === 'allowed'}
		<form
			class="flex flex-col gap-2"
			onsubmit={(e) => {
				e.preventDefault();
				runRenameTable();
			}}
		>
			<Field.Root
				label="Rename table to"
				description="The table moves within its namespace, and this page follows it to its new name."
			>
				{#snippet children(control)}
					<Input
						{...control}
						autocomplete="off"
						disabled={isProtected}
						bind:value={renameTableTo}
					/>
				{/snippet}
			</Field.Root>
			<div class="self-start">
				<GatedAction allowed={!isProtected} reason={PROTECTED}>
					<Button
						size="sm"
						type="submit"
						disabled={!isProtected && (dangerBusy || !renameTableTo.trim())}>Rename</Button
					>
				</GatedAction>
			</div>
		</form>
	{/if}
	{#if deregisterGate === 'allowed'}
		<div class="flex items-start justify-between gap-4">
			<div class="flex min-w-0 flex-col gap-1">
				<h3 class="text-sm">Take it out of the catalog</h3>
				<p class="text-muted-foreground text-sm">
					Its data stays where it is, and the catalog forgets the table and who may reach it.
				</p>
			</div>
			<GatedAction allowed={!isProtected} reason={PROTECTED}>
				<Button
					variant="secondary"
					size="sm"
					disabled={dangerBusy}
					onclick={() => openDanger('deregister')}
				>
					Deregister
				</Button>
			</GatedAction>
		</div>
	{/if}
	{#if dropGate === 'allowed'}
		<div class="flex items-start justify-between gap-4">
			<div class="flex min-w-0 flex-col gap-1">
				<h3 class="text-sm">Drop it</h3>
				<p class="text-muted-foreground text-sm"><AfterADrop id={table} /></p>
			</div>
			<GatedAction allowed={!isProtected} reason={PROTECTED}>
				<Button
					variant="destructive"
					size="sm"
					disabled={dangerBusy}
					onclick={() => openDanger('drop')}
				>
					<Trash2 aria-hidden="true" /> Drop table
				</Button>
			</GatedAction>
		</div>
	{/if}
	{#if all.every((gate) => gate === 'refused')}
		<p class="text-muted-foreground text-sm" data-testid="danger-none">
			You may not protect, rename, deregister or drop this table: {MODIFIERS_ONLY}.
		</p>
	{/if}
	{#if dangerError && !dangerOpen}
		<Alert.Root live="assertive" variant="destructive" size="sm"
			><Alert.Title>{dangerError}</Alert.Title></Alert.Root
		>
	{/if}
</section>

<ConfirmByName
	bind:open={dangerOpen}
	title="{dangerAction === 'deregister' ? 'Deregister' : 'Drop'} table {shortName}"
	name={shortName}
	actionLabel={dangerAction === 'deregister' ? 'Deregister' : 'Drop table'}
	busy={dangerBusy}
	error={dangerError}
	onconfirm={confirmDanger}
>
	{#if dangerAction === 'deregister'}
		The catalog forgets <strong>{catalogPath(table)}</strong>, with its labels and who may reach it.
		Its data stays where it is, and the table can be registered again from there.
	{:else}
		This drops <strong>{catalogPath(table)}</strong> with every version, tag and branch.
		<AfterADrop id={table} />
	{/if}
</ConfirmByName>
