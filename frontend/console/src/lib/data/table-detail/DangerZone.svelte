<script lang="ts">
	// #85 the table's last settings: rename (navigates to the renamed id), its deletion protection, and deregister
	// and drop, each of which asks for the table's name, typed, as does clearing the protection (turning it on is
	// one press: it only refuses more). The confirm travels WITH this section: its open and
	// action state is this workflow's own. Shown in the table's Settings menu.
	//
	// Split out of TableDetail.svelte (#98). Mounted under the parent's `{#key table}`, so the
	// instance never survives a navigation — an armed confirm dies with it. No `onchanged` prop:
	// every success here leaves the page (the id no longer names this table).
	import * as Alert from '@riksarkivet/ui/alert';
	import { Button } from '@riksarkivet/ui/button';
	import { ConfirmByName } from '@riksarkivet/ui/confirm-by-name';
	import * as Field from '@riksarkivet/ui/field';
	import { Input } from '@riksarkivet/ui/input';
	import { Switch } from '@riksarkivet/ui/switch';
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

	// Each control renders only where the reader's own verdict allows it, the table's and its
	// namespace's asked in one batch self-view: a rename drops the table here and creates it again in
	// the same namespace, a deregister and a drop are the table's modifier's.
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
	// The flag is read only by whoever may set it, so it is asked for only once the verdict allows it.
	const protectionRead = $derived(
		protectGate.state === 'allowed' ? fetchTableProtection(table) : null,
	);
	const protection = $derived(protectionRead?.current);
	let protectBusy = $state(false);
	let protectError = $state<string | null>(null);
	/** The flag a write's answer reported, which the switch shows until the page reads the table again. */
	let answered = $state<boolean | null>(null);
	const isProtected = $derived(answered ?? (protection?.ok === true && protection.data.protected));
	let clearOpen = $state(false);
	/** The table's own name, typed to confirm a deregister or a drop. */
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
				// a refusal changed nothing: the switch shows the table's state, read again
				answered = null;
				await protectionRead?.refresh();
			}
		} finally {
			protectBusy = false;
		}
	}

	/** The switch is bound to the table's state: a press asks for a change and never moves it on its own. */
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
			dangerError = `The ${action} answer was not understood: ${String(err)}`;
		} finally {
			// A refusal leaves the dialog open with the name still typed, beside the reason, so the reader can read it
			// and try again; any close clears what was typed, so the next opening waits for the name once more.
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
				// the old id no longer exists — follow the table to its renamed detail page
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
