<script lang="ts">
	// The commit log's selected commit (#113): the run the catalog recorded behind it (`VersionRun`), its raw
	// transaction fields, uninterpreted, and the two actions that act on THIS version, tag it and restore it. Each
	// action opens a dialog of its own; the log mounts this panel keyed by version, so selecting another commit
	// starts it afresh.
	//
	// Restore MINTS A FRESH VERSION pointing at the old data, so nothing is orphaned and no branch becomes
	// unreachable. It does move the table's tip, so it asks for the version to be typed, and it refuses when the
	// tip moved under the page.
	import { Button } from '@riksarkivet/ui/button';
	import { ConfirmByName } from '@riksarkivet/ui/confirm-by-name';
	import * as Table from '@riksarkivet/ui/table';
	import { formatZoned } from '@riksarkivet/ui/utils';
	import { History, Tag, X } from '@lucide/svelte';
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
		/** The version the page believes is current, for the restore staleness check. */
		currentVersion: number | null;
		/** The versions the log lists, for the tag dialog. */
		versionOptions: { value: string; label: string }[];
		onclose: () => void;
		/** A restore landed: the log closes this panel and reads itself and the page again. */
		onrestored: () => Promise<void>;
		/** The restore's advisory, which the log keeps on screen after this panel closes. */
		onnote: (note: string | null) => void;
		/** A tag landed: the page reads its aggregate again. */
		onchange: () => void;
	} = $props();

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
			// Expected-version precondition, client-side: `RestoreTableRequest` carries only the target, so a
			// restore from a stale page would silently win over a concurrent commit. Re-read the tip first and
			// refuse on a mismatch. Not atomic — the catalog needs an `expected_version` to close the race —
			// and when the endpoint is unavailable the check cannot run at all, which the UI states.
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
	<div class="flex flex-wrap gap-2">
		<Button variant="outline" size="sm" onclick={() => (tagOpen = true)}>
			<Tag aria-hidden="true" /> Tag v{row.version}
		</Button>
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
