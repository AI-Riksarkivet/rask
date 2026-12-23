<script lang="ts">
	// One version of a table: its run, its transaction's fields, and the actions that tag or restore it. Key it by
	// version, or its dialogs keep the state of the version before.
	import { Button } from '@ui-kit/core/button';
	import { ConfirmByName } from '@ui-kit/core/confirm-by-name';
	import * as Table from '@ui-kit/core/table';
	import { formatZoned } from '@ui-kit/core/utils';
	import { History, Tag, X } from '@lucide/svelte';
	import WriteGateNote from '#lib/people/WriteGateNote.svelte';
	import { gatesFor } from '#lib/remote/my-permissions.svelte.ts';
	import { fetchTableHistory } from './catalog';
	import { rawFields, type LogRow } from './history';
	import { restoreTableVersion } from './remote/catalog.api';
	import RefDialog from './RefDialog.svelte';
	import VersionRun from './VersionRun.svelte';

	let {
		table,
		row,
		currentVersion,
		versionOptions,
		onclose,
		onrestored,
		onnote,
		onchange,
	}: {
		table: string;
		row: LogRow;
		/** The newest version the page has read. */
		currentVersion: number | null;
		/** The tag dialog's choices. */
		versionOptions: { value: string; label: string }[];
		onclose: () => void;
		/** After a restore; the caller must read the log and the table again. */
		onrestored: () => Promise<void>;
		/** A warning about the restore, to be shown after this panel has closed. */
		onnote: (note: string | null) => void;
		/** After a tag; the caller must read the table again. */
		onchange: () => void;
	} = $props();

	const gates = gatesFor(() => ({ kind: 'table', id: table }), ['can_create_tag', 'can_restore']);

	let tagOpen = $state(false);
	let restoreOpen = $state(false);
	let restoreBusy = $state(false);
	let restoreError = $state<string | null>(null);
	const fields = $derived(rawFields(row.txn));

	async function runRestore(): Promise<void> {
		if (restoreBusy) return;
		restoreBusy = true;
		restoreError = null;
		onnote(null);
		try {
			// The restore's request names no expected version, so a restore from an old page would hide a commit
			// made since. This check narrows that race and does not close it.
			const tip = await fetchTableHistory(table, 1);
			if (tip.ok) {
				const newest = tip.data.versions[0]?.version ?? null;
				if (newest !== null && currentVersion !== null && newest !== currentVersion) {
					restoreError = `The table moved to v${newest} while this page was open (it showed v${currentVersion}). Reload before restoring — otherwise this would land on top of someone else's commit.`;
					return;
				}
			} else {
				onnote(
					'The concurrent-write check could not run (the catalog did not serve the commit log), so this restore was not verified against the current tip.',
				);
			}
			const res = await restoreTableVersion({ table, version: row.version });
			if (res.ok) {
				restoreOpen = false;
				await onrestored();
			} else if (res.status === 401) {
				restoreError = 'Sign in to restore a version.';
			} else if (res.status === 403) {
				restoreError = 'You may not restore a version of this table: that is its modifier’s.';
			} else {
				restoreError = res.detail;
			}
		} finally {
			restoreBusy = false;
		}
	}
</script>

<div class="bg-card mt-3 flex flex-col gap-3 p-4" data-testid="commit-panel">
	<div class="flex items-center gap-2">
		<span class="font-mono text-sm">v{row.version}</span>
		<span class="text-muted-foreground text-[0.8125rem]"
			>{row.operation ?? 'operation not recorded'}</span
		>
		<Button
			variant="ghost"
			size="icon-xs"
			class="ml-auto"
			aria-label="Close version {row.version}"
			onclick={onclose}><X aria-hidden="true" /></Button
		>
	</div>
	<VersionRun {table} version={row.version} />
	<dl class="grid grid-cols-[max-content_1fr] gap-x-3 gap-y-0.5 text-[0.8125rem]">
		<dt class="text-muted-foreground">Committed</dt>
		<dd class="font-mono [overflow-wrap:anywhere]">
			{row.committed != null ? formatZoned(row.committed) : '—'}
			{#if row.naive && row.committed == null}
				<span class="text-muted-foreground"
					>· as written, with no offset: <code>{row.naive}</code></span
				>
			{/if}
		</dd>
	</dl>
	<h3 class="text-muted-foreground text-[0.6875rem] tracking-[0.07em] uppercase">
		Raw transaction fields
	</h3>
	{#if fields.length === 0}
		<p class="text-muted-foreground text-[0.8125rem]">
			The transaction carried no detail fields beyond its operation.
		</p>
	{:else}
		<Table.Root aria-label="Raw transaction fields of version {row.version}">
			<Table.Body>
				{#each fields as field (field.key)}
					<Table.Row>
						<Table.Head scope="row" class="w-2/5 font-mono normal-case tracking-normal"
							>{field.key}</Table.Head
						>
						<Table.Cell class="font-mono whitespace-normal [overflow-wrap:anywhere]"
							>{field.value}</Table.Cell
						>
					</Table.Row>
				{/each}
			</Table.Body>
		</Table.Root>
	{/if}
	<WriteGateNote gates={gates.all} />
	<div class="flex flex-wrap gap-2">
		{#if gates.may('can_create_tag')}
			<Button variant="outline" size="sm" onclick={() => (tagOpen = true)}>
				<Tag aria-hidden="true" /> Tag v{row.version}
			</Button>
		{/if}
		{#if gates.may('can_restore')}
			<Button
				variant="outline"
				size="sm"
				onclick={() => {
					restoreError = null;
					onnote(null);
					restoreOpen = true;
				}}
			>
				<History aria-hidden="true" /> Restore v{row.version}
			</Button>
		{/if}
	</div>
</div>

<RefDialog
	bind:open={tagOpen}
	mode={{ kind: 'tag', version: row.version }}
	{table}
	{versionOptions}
	{onchange}
/>

<ConfirmByName
	bind:open={restoreOpen}
	title="Restore version {row.version}"
	name="v{row.version}"
	actionLabel="Restore"
	busy={restoreBusy}
	error={restoreError}
	onconfirm={runRestore}
>
	A new version is written holding the data of v{row.version}; every version after it stays, so
	nothing is lost. It becomes the table’s latest version.
</ConfirmByName>
