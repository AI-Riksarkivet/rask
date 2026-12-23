<script lang="ts">
	// One version of a table: who wrote it and when, what it was made from, what it changed, and the actions that tag or
	// restore it. Key it by version, or its dialogs keep the state of the version before.
	import * as Alert from '@ui-kit/core/alert';
	import { AlertDialog } from '@ui-kit/core/alert-dialog';
	import { Badge } from '@ui-kit/core/badge';
	import { Button } from '@ui-kit/core/button';
	import { CopyButton } from '@ui-kit/core/copy-button';
	import { Spinner } from '@ui-kit/core/spinner';
	import { toast } from '@ui-kit/core/toast';
	import { History, Tag } from '@lucide/svelte';
	import { Subject } from '#lib/access/identity/index.ts';
	import Fold from '#lib/Fold.svelte';
	import Moment from '#lib/Moment.svelte';
	import ReadFailed from '#lib/ReadFailed.svelte';
	import { gatesFor } from '#lib/remote/my-permissions.svelte.ts';
	import type { tableHref } from '#lib/scope.ts';
	import { onThisPage } from '#lib/this-page.ts';
	import { unlessBusy } from '#lib/unless-busy.ts';
	import { MODIFIERS_ONLY, writeFailed } from '#lib/write-failed.ts';
	import { fetchTableHistory, type HistoryRow } from './catalog.ts';
	import ColumnsChanged from './ColumnsChanged.svelte';
	import {
		changesColumns,
		didWords,
		filesMerged,
		isUpkeep,
		kindOf,
		KIND_WORDS,
		rawFields,
		rowsHeld,
	} from './commit-words.ts';
	import MadeFrom from './MadeFrom.svelte';
	import { branchIsGone, noRecordedCommit, versionName } from './provenance.ts';
	import RefDialog from './RefDialog.svelte';
	import { fetchVersionProvenance, restoreTableVersion } from './remote/catalog.api.ts';

	let {
		table,
		version,
		branch = undefined,
		row,
		unlisted = '',
		tags,
		latest,
		versionOptions,
		hrefOf,
		onask,
		onrestored,
		onnote,
	}: {
		table: string;
		version: number;
		/** Absent for main. */
		branch?: string | undefined;
		/** Its row of the list; `null` for a version that the list does not hold. */
		row: HistoryRow | null;
		/** Why the list does not hold it. */
		unlisted?: string;
		tags: readonly string[];
		/** The table's newest version. */
		latest: number | null;
		/** The tag dialog's choices. */
		versionOptions: { value: string; label: string }[];
		/** Where the tables that it was made from lead. */
		hrefOf: typeof tableHref;
		/** As a dialog about this version opens. The caller must keep the panel on it until another is chosen, or a write
		 *  from elsewhere would take the dialog away. */
		onask: () => void;
		/** After a restore; the caller must read the versions again. */
		onrestored: () => Promise<void>;
		/** A warning about the restore, which must outlast this panel. */
		onnote: (note: string | null) => void;
	} = $props();

	const gates = gatesFor(() => ({ kind: 'table', id: table }), ['can_create_tag', 'can_restore']);

	const read = $derived(
		fetchVersionProvenance(branch === undefined ? { table, version } : { table, version, branch }),
	);
	const answer = $derived(read.current);
	const run = $derived(answer?.ok ? answer.data : null);

	const commit = $derived(
		row ?? (run === null ? null : { version, recorded_operation: run.operation }),
	);
	const did = $derived(
		row !== null ? didWords(row) : commit === null ? '' : KIND_WORDS[kindOf(commit)],
	);
	const unrecorded = $derived(answer?.ok === false && noRecordedCommit(answer));
	const gone = $derived(answer?.ok === false && branchIsGone(answer));
	/** An index build or a compaction reads no other table. */
	const madeOfNothing = $derived(
		commit !== null && isUpkeep(commit) && (run === null || run.inputs.length === 0),
	);
	const job = $derived(row?.job ?? run?.job ?? null);
	const namespace = $derived(row?.job_namespace ?? run?.job_namespace ?? null);
	const runId = $derived(row?.run_id ?? run?.run_id ?? null);
	const at = $derived(row?.timestamp ?? run?.committed_at ?? null);
	const author = $derived(row?.author ?? run?.author ?? null);
	const predicate = $derived(row?.predicate ?? null);

	let tagOpen = $state(false);
	let restoreOpen = $state(false);
	let restoreBusy = $state(false);
	let restoreError = $state<string | null>(null);

	async function runRestore(): Promise<void> {
		if (restoreBusy) return;
		restoreBusy = true;
		restoreError = null;
		onnote(null);
		// The address can name another version by the time the catalog answers, and this one was confirmed.
		const confirmed = { table, version };
		const [seen, stillHere] = [latest, onThisPage()];
		try {
			// The restore's request names no expected version, so a restore from an old page would hide a commit
			// made since. This check narrows that race and does not close it.
			const tip = await fetchTableHistory(confirmed.table, 1);
			if (tip.ok) {
				const newest = tip.data.versions[0]?.version ?? null;
				if (newest !== null && seen !== null && newest !== seen) {
					restoreError = `The table moved to v${newest} while this page was open, which shows v${seen}. Reload before you restore, or it would go on top of what someone else wrote.`;
					return;
				}
			} else {
				onnote(
					'Whether someone wrote the table meanwhile could not be checked before this restore, because the catalog did not answer.',
				);
			}
			const res = await restoreTableVersion(confirmed);
			if (res.ok) {
				restoreOpen = false;
				toast.success(`Restored v${confirmed.version}`, {
					description: 'Its data is the table’s latest version now.',
				});
				if (stillHere()) await onrestored();
			} else {
				restoreError = writeFailed(res, {
					act: 'restore a version of this table',
					maybe: 'the version may have been restored',
					rule: MODIFIERS_ONLY,
				});
			}
		} finally {
			restoreBusy = false;
		}
	}
</script>

{#snippet group(name: string)}
	<h4 class="text-muted-foreground text-xs">{name}</h4>
{/snippet}

<section
	class="flex min-w-0 flex-col gap-5 p-4 text-sm"
	aria-labelledby="version-heading"
	data-testid="version-panel"
>
	<div class="flex items-start gap-3">
		<div class="flex min-w-0 flex-col gap-1">
			<h3 id="version-heading" class="flex flex-wrap items-center gap-2 text-base">
				<span class="text-muted-foreground font-normal">{versionName(version, branch)}</span>
				{did}
				{#if row !== null && version === latest}<Badge variant="success">Latest</Badge>{/if}
				{#each tags as tag (tag)}<Badge variant="secondary">{tag}</Badge>{/each}
			</h3>
			{#if at !== null}
				<p class="text-muted-foreground flex flex-wrap items-center gap-x-1.5">
					<Moment {at} />
					{#if author}
						<span>by</span>
						<Subject value={author} class="text-foreground" />
						{#if madeOfNothing && job}
							<span>with the job <span class="text-foreground">{job}</span></span>
						{/if}
					{:else}
						<span>by nobody the catalog recorded</span>
					{/if}
				</p>
			{/if}
			{#if row !== null}
				<p>{rowsHeld(row)}</p>
			{:else if gone}
				<p>The table has no branch {branch} now, so nothing is known of this version.</p>
			{:else}
				<p>
					{unlisted}
					{#if unrecorded}The catalog recorded nothing of it.{/if}
				</p>
			{/if}
		</div>
		{#if row !== null}
			<div class="ml-auto flex shrink-0 gap-2">
				{#if gates.may('can_create_tag')}
					<Button
						variant="secondary"
						size="sm"
						onclick={() => {
							onask();
							tagOpen = true;
						}}
					>
						<Tag aria-hidden="true" /> Tag
					</Button>
				{/if}
				{#if gates.may('can_restore') && version !== latest}
					<Button
						variant="secondary"
						size="sm"
						onclick={() => {
							restoreError = null;
							onnote(null);
							onask();
							restoreOpen = true;
						}}
					>
						<History aria-hidden="true" /> Restore
					</Button>
				{/if}
			</div>
		{/if}
	</div>

	{#if !madeOfNothing && !(row === null && (unrecorded || gone))}
		<div class="flex flex-col gap-2">
			{@render group('Made from')}
			{#if answer === undefined}
				<Spinner label="Reading what it was made from…" showLabel />
			{:else if run !== null}
				<MadeFrom {run} {hrefOf} />
			{:else if unrecorded && commit !== null && kindOf(commit) === 'cloned'}
				<p class="text-muted-foreground">Lineage shows the table that it was cloned from.</p>
			{:else if unrecorded}
				<p class="text-muted-foreground">The catalog did not record what it was made from.</p>
			{:else if !answer.ok}
				<ReadFailed
					what="What it was made from"
					failure={answer}
					onretry={() => void read.refresh()}
				/>
			{/if}
		</div>
	{/if}

	{#if row !== null && (predicate !== null || (version > 1 && (changesColumns(row) || kindOf(row) === 'compacted')))}
		<div class="flex flex-col gap-2">
			{@render group('What changed')}
			{#if predicate !== null}
				<p>The rows where <code class="[overflow-wrap:anywhere]">{predicate}</code></p>
			{:else if kindOf(row) === 'compacted'}
				<p class="max-w-[78ch]">{filesMerged(row)}</p>
			{:else}
				<ColumnsChanged {table} {version} />
			{/if}
		</div>
	{/if}

	{#if row !== null || run !== null}
		<Fold label="Run id and technical details">
			<dl
				class="mt-2 grid grid-cols-[max-content_minmax(0,1fr)] items-baseline gap-x-4 gap-y-1 font-mono text-xs [&_dt]:text-muted-foreground [&_dd]:[overflow-wrap:anywhere]"
			>
				<dt>run</dt>
				<dd>
					{#if runId !== null}
						{runId}
						<CopyButton value={runId} label="run id" />
					{:else}none named{/if}
				</dd>
				{#if namespace !== null}
					<dt>job namespace</dt>
					<dd>{namespace}</dd>
				{/if}
				{#each row === null ? [] : rawFields(row) as field (field.key)}
					<dt>{field.key}</dt>
					<dd>{field.value}</dd>
				{/each}
			</dl>
		</Fold>
	{/if}
</section>

<RefDialog bind:open={tagOpen} mode={{ kind: 'tag', version }} {table} {versionOptions} />

<!-- No name is typed, because a restore takes nothing away. -->
<AlertDialog.Root
	bind:open={
		() => restoreOpen,
		unlessBusy(
			() => restoreBusy,
			(next) => (restoreOpen = next),
		)
	}
>
	<AlertDialog.Content>
		<AlertDialog.Title>Restore version {version}</AlertDialog.Title>
		<AlertDialog.Description>
			A new version is written with the data and the columns of v{version}, and whoever reads the
			table reads that from then on. {latest === null ? 'The latest version' : `v${latest}`} and every
			other version stay, so nothing is lost.
		</AlertDialog.Description>
		{#if restoreError !== null}
			<Alert.Root live="assertive" variant="destructive" size="sm">
				<Alert.Title>{restoreError}</Alert.Title>
			</Alert.Root>
		{/if}
		<div class="flex justify-end gap-2">
			<AlertDialog.Cancel disabled={restoreBusy}>Cancel</AlertDialog.Cancel>
			<Button disabled={restoreBusy} onclick={runRestore}
				>{restoreBusy ? 'Restoring…' : `Restore v${version}`}</Button
			>
		</div>
	</AlertDialog.Content>
</AlertDialog.Root>
