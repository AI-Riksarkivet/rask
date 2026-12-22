<script lang="ts">
	// The settings that rename, protect, deregister and drop a table. A deregister, a drop and clearing the protection
	// need the table's name typed. A rename, a deregister and a drop leave the page, because its address no longer names
	// the table.
	import * as Alert from '@ui-kit/core/alert';
	import { Button } from '@ui-kit/core/button';
	import { ConfirmByName } from '@ui-kit/core/confirm-by-name';
	import * as Field from '@ui-kit/core/field';
	import { Input } from '@ui-kit/core/input';
	import { Switch } from '@ui-kit/core/switch';
	import { leafSegment, namespacePrefix, warehouseOf } from '#lib/api/identifiers.ts';
	import { projectHref, tableHref, warehouseHref, type Scope } from '#lib/scope.ts';
	import { Trash2 } from '@lucide/svelte';
	import { goto } from '$app/navigation';
	import { deregisterTable, dropTable, renameTable } from '../remote/catalog.api';
	import { dropRecoveryText } from '../drop-recovery';
	import { DropRecoveryRead } from '../drop-recovery-read.svelte.ts';
	import { parentNamespace } from '#lib/api/identifiers.ts';
	import { gateOf, judge } from '#lib/remote/my-permissions.svelte.ts';
	import WriteGateNote from '#lib/people/WriteGateNote.svelte';
	import { fetchTableProtection, setTableProtection } from '../remote/table-health.api';

	let { table, scope }: { table: string; scope: Scope } = $props();

	// A rename needs `can_drop` on the table and `can_create_table` on its namespace.
	const namespace = $derived(parentNamespace(table));
	$effect(() => {
		judge([
			{ kind: 'table', id: table, relations: ['can_drop', 'can_deregister', 'can_set_protection'] },
			{ kind: 'namespace', id: namespace, relations: ['can_create_table'] },
		]);
	});
	const renameGate = $derived.by(() => {
		const own = gateOf('table', table, ['can_drop']);
		return own.state === 'allowed' ? gateOf('namespace', namespace, ['can_create_table']) : own;
	});
	const deregisterGate = $derived(gateOf('table', table, ['can_deregister']));
	const dropGate = $derived(gateOf('table', table, ['can_drop']));
	const protectGate = $derived(gateOf('table', table, ['can_set_protection']));
	// The catalog lets only someone who may set the protection read it.
	const protectionRead = $derived(
		protectGate.state === 'allowed' ? fetchTableProtection(table) : null,
	);
	const protection = $derived(protectionRead?.current);
	let protectBusy = $state(false);
	let protectError = $state<string | null>(null);
	/** What the last write answered; it wins over the older read. */
	let answered = $state<boolean | null>(null);
	const isProtected = $derived(answered ?? (protection?.ok === true && protection.data.protected));
	let clearOpen = $state(false);
	/** What must be typed to confirm. */
	const shortName = $derived(leafSegment(table));

	async function setProtected(next: boolean): Promise<void> {
		if (protectBusy) return;
		protectBusy = true;
		protectError = null;
		try {
			const res = await setTableProtection({ table, protect: next });
			if (res.ok) {
				answered = res.data.protected;
				clearOpen = false;
			} else {
				protectError =
					res.status === 403
						? 'You may not change this table’s protection: that is its owner’s.'
						: res.detail;
				answered = null;
				await protectionRead?.refresh();
			}
		} finally {
			protectBusy = false;
		}
	}

	/** Asks for the change; the switch moves when the catalog has answered. */
	function pressProtection(next: boolean): void {
		if (next) void setProtected(true);
		else {
			protectError = null;
			clearOpen = true;
		}
	}
	const anyAllowed = $derived(
		[renameGate, deregisterGate, dropGate, protectGate].some((g) => g.state === 'allowed'),
	);

	let renameTableTo = $state('');
	let dangerBusy = $state(false);
	let dangerError = $state<string | null>(null);
	let dangerOpen = $state(false);
	let dangerAction = $state<'drop' | 'deregister' | null>(null);
	const nsPrefix = $derived(namespacePrefix(table));

	// Whether a drop can be undone depends on the warehouse.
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
		if (status === 401) dangerError = `Sign in to ${action} this table.`;
		else if (status === 403)
			dangerError = `You may not ${action} this table: that is its modifier’s.`;
		else if (status === 409 && action !== 'rename')
			dangerError = `The table is protected: clear its protection above before you ${action} it.`;
		else if (status === 0)
			dangerError = `The catalog did not answer: the ${action} was not applied.`;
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
			dangerError = `The ${action} answer was not understood: ${String(err)}`;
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
		const newId = `${nsPrefix}${to}`;
		try {
			const res = await renameTable({ table, newName: to });
			if (res.ok) {
				renameTableTo = '';
				// eslint-disable-next-line svelte/no-navigation-without-resolve -- an href #lib/scope.ts resolved
				await goto(tableHref(scope, newId));
			} else if (res.status === 409) {
				dangerError = `A table named ${newId} already exists.`;
			} else {
				dangerFail('rename', res.status, res.detail);
			}
		} catch (err) {
			dangerError = `The rename answer was not understood: ${String(err)}`;
		} finally {
			dangerBusy = false;
		}
	}
</script>

<section class="flex flex-col gap-6" data-testid="table-danger">
	<WriteGateNote gates={[renameGate, deregisterGate, dropGate, protectGate]} />
	{#if renameGate.state === 'allowed'}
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
					<Input {...control} class="font-mono" autocomplete="off" bind:value={renameTableTo} />
				{/snippet}
			</Field.Root>
			<Button
				size="sm"
				type="submit"
				class="self-start"
				disabled={dangerBusy || !renameTableTo.trim()}>Rename</Button
			>
		</form>
	{/if}
	{#if protectGate.state === 'allowed'}
		<div class="flex flex-col gap-1.5" data-testid="table-protection">
			<Field.Root label="Protected from a drop" inline>
				{#snippet children(control)}
					<Switch
						{...control}
						bind:checked={() => isProtected, pressProtection}
						disabled={protectBusy || protection?.ok !== true}
					/>
				{/snippet}
			</Field.Root>
			<p class="text-muted-foreground text-[0.8125rem]">
				{#if protection === undefined}
					Reading whether the table is protected…
				{:else if !protection.ok}
					Whether the table is protected could not be read (HTTP {protection.status}).
				{:else if isProtected}
					A drop is refused until the protection is cleared{answered === null &&
					protection.data.set_by
						? `; set by ${protection.data.set_by}`
						: ''}.
				{:else}
					Turn it on and a drop is refused until someone clears it.
				{/if}
			</p>
			{#if protectError && !clearOpen}
				<Alert.Root live="assertive" variant="destructive" size="sm"
					><Alert.Title>{protectError}</Alert.Title></Alert.Root
				>
			{/if}
		</div>
	{/if}
	{#if deregisterGate.state === 'allowed' || dropGate.state === 'allowed'}
		<div class="flex flex-col gap-2">
			<div class="flex flex-wrap gap-2">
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
						<Trash2 aria-hidden="true" /> Drop table
					</Button>
				{/if}
			</div>
			<p class="text-muted-foreground text-[0.8125rem]">
				Deregister detaches the table from the catalog and leaves its data where it is; drop deletes
				it, and its warehouse decides for how long it can be brought back.
			</p>
		</div>
	{/if}
	{#if !anyAllowed && [renameGate, deregisterGate, dropGate, protectGate].every((g) => g.state === 'refused')}
		<p class="text-muted-foreground text-[0.8125rem]" data-testid="danger-none">
			You may not rename, protect, deregister or drop this table: that is its modifier’s.
		</p>
	{/if}
	{#if dangerError && !dangerOpen}
		<Alert.Root live="assertive" variant="destructive" size="sm"
			><Alert.Title>{dangerError}</Alert.Title></Alert.Root
		>
	{/if}
</section>

<ConfirmByName
	bind:open={clearOpen}
	title="Clear the drop protection of {shortName}"
	name={shortName}
	actionLabel="Clear protection"
	busy={protectBusy}
	error={protectError}
	onconfirm={() => setProtected(false)}
>
	Once cleared, whoever may drop <span class="font-mono">{table}</span> can drop it, and nothing asks
	again.
</ConfirmByName>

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
		This detaches <span class="font-mono">{table}</span> from the catalog. Its data stays where it is,
		but the catalog forgets the name and every grant on it is revoked.
	{:else}
		This drops <span class="font-mono">{table}</span> with every version, tag and branch:
		{#if recovery.current}{dropRecoveryText(recovery.current)}.{:else}reading how long it stays
			recoverable…{/if}
	{/if}
</ConfirmByName>
