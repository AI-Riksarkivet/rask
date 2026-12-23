<script lang="ts">
	// What maintenance does to a table: which old versions it keeps, what its last run did, and the work it leaves to a job
	// of the reader's own. Read only; `OldVersions` sets the table's policy.
	import * as Alert from '@ui-kit/core/alert';
	import { cardVariants } from '@ui-kit/core/card';
	import * as CodeBlock from '@ui-kit/core/code-block';
	import { Spinner } from '@ui-kit/core/spinner';
	import { formatBytes } from '@ui-kit/core/utils';
	import { capitalised } from '#lib/capitalised.ts';
	import { failedInWords } from '#lib/failed-in-words.ts';
	import Moment from '#lib/Moment.svelte';
	import { figure, plural } from '#lib/plural.ts';
	import { ALWAYS_KEPT, governedBy, keptInWords, type EffectivePolicy } from '#lib/policies.ts';
	import { gatesFor } from '#lib/remote/my-permissions.svelte.ts';
	import { asSentence } from '#lib/sentence.ts';
	import {
		DUE_PAGE_LIMIT,
		DUE_PAGES,
		fetchLastPass,
		fetchTableDue,
		type DueTable,
	} from '../remote/table-health.api';

	let {
		table,
		effectivePolicy,
		policyUnavailable,
	}: {
		table: string;
		/** `null` where nothing was read, for a table that holds no version yet. */
		effectivePolicy: EffectivePolicy | null;
		policyUnavailable: boolean;
	} = $props();

	// The reads and their answers are separate deriveds, because a derived does not track the state of a read that it
	// created itself.
	const passRead = $derived(fetchLastPass(table));
	const pass = $derived(passRead.current);
	// The due list leaves out what its reader may not maintain, so nothing on it says nothing to anyone else.
	const gates = gatesFor(() => ({ kind: 'table', id: table }), ['can_maintain']);
	const dueRead = $derived(gates.may('can_maintain') ? fetchTableDue(table) : null);
	const due = $derived(dueRead?.current);
	const jobs = $derived(due?.ok ? (due.data.record?.jobs ?? []) : []);
	/** The jobs as calls of Lance's Python. */
	const calls = $derived(
		[
			'# ds is this table, opened as the Connect tab shows',
			...jobs.map((job) => {
				if (job.operation === 'compact') {
					const rows = job.options.target_rows_per_fragment;
					return `ds.optimize.compact_files(${rows ? `target_rows_per_fragment=${rows}` : ''})`;
				}
				const { index_names: names, num_indices_to_merge: parts } = job.options;
				const merge = typeof parts === 'number' ? `, num_indices_to_merge=${parts}` : '';
				return `ds.optimize.optimize_indices(index_names=${JSON.stringify(names)}${merge})`;
			}),
		].join('\n'),
	);
	/** What an index on the due list lacks. */
	function lacks({ name, segments, unindexed_rows: rows }: DueTable['indices'][number]): string {
		const merged = jobs.some(
			(job) =>
				job.operation === 'optimize_indices' &&
				job.options.index_names.includes(name) &&
				typeof job.options.num_indices_to_merge === 'number',
		);
		return [
			...(rows > 0 ? [`does not cover ${plural(rows, 'newer row')}`] : []),
			...(merged ? [`is in ${plural(segments, 'part')}, which every search reads`] : []),
		].join(' and ');
	}
	const removal = $derived(pass?.ok ? (pass.data?.last_removal ?? null) : null);
	/** What the last run itself removed. One that failed or stopped on a branch can have removed something of main. */
	const removedNow = $derived(pass?.ok && removal?.at === pass.data?.attempted_at ? removal : null);

	const TILE = cardVariants({ class: 'flex flex-col gap-1.5 p-4 text-sm' });
	const NOTE = 'text-muted-foreground';
</script>

{#snippet removed({ versions, bytes }: { versions: number; bytes: number })}
	{versions > 0 ? plural(versions, 'old version') : 'files that no version used'}{bytes > 0
		? `, which freed ${formatBytes(bytes)}`
		: ''}
{/snippet}

<section aria-labelledby="health-heading" class="flex flex-col gap-3" data-testid="table-health">
	<div class="flex flex-col gap-1">
		<h2 id="health-heading" class="text-base">Maintenance</h2>
		<p class="{NOTE} max-w-[78ch] text-sm">
			The lakehouse removes old versions, and files that nothing uses, by itself. It never rewrites
			your data: merging small files and updating an index are left to a job of your own.
		</p>
	</div>
	<div class="grid grid-cols-3 gap-3">
		<div class={TILE} data-testid="health-policy">
			<h3>Old versions</h3>
			{#if policyUnavailable}
				<Alert.Root variant="warning" size="sm">
					<Alert.Title>For how long they are kept could not be read right now.</Alert.Title>
				</Alert.Root>
			{:else if effectivePolicy === null}
				<p class={NOTE}>This table has none yet.</p>
			{:else}
				<p>{keptInWords(effectivePolicy)}</p>
				<p class={NOTE}>{ALWAYS_KEPT} {governedBy(effectivePolicy)}</p>
			{/if}
		</div>

		<div class={TILE} data-testid="health-last-pass">
			<h3>Last run</h3>
			{#if pass === undefined}
				<Spinner label="Reading the last run…" showLabel />
			{:else if !pass.ok}
				<p class={NOTE}>It could not be read: {failedInWords(pass)}.</p>
			{:else if pass.data === null}
				<p>Maintenance has not run on this table yet.</p>
			{:else}
				{@const { attempted_at: at, outcome, summary, consecutive_failures: failures } = pass.data}
				<p>
					<Moment {at} />.
					{#if outcome === 'failed'}
						{failures > 1
							? `It failed, as did the ${plural(failures - 1, 'run')} before it.`
							: 'It failed.'}
					{/if}
					{#if removedNow !== null}
						It removed {@render removed(removedNow)}{outcome === 'declined'
							? ', and left the rest alone'
							: ''}.
					{:else if outcome === 'declined'}
						It left the table alone.
					{:else if outcome === 'ok'}
						There was nothing to remove.
					{/if}
				</p>
				{#if outcome !== 'ok'}
					<p class={NOTE}>{asSentence(capitalised(summary))}</p>
				{/if}
				{#if removal !== null && removedNow === null}
					<p class={NOTE}>
						It last removed something on <Moment at={removal.at} />: {@render removed(removal)}.
					</p>
				{/if}
			{/if}
		</div>

		<div class={TILE} data-testid="health-due">
			<h3>For your own job</h3>
			{#if gates.of('can_maintain') === 'refused'}
				<p class={NOTE}>What waits is shown to those who may maintain the table.</p>
			{:else if gates.of('can_maintain') === 'unanswered'}
				<p class={NOTE}>What waits could not be read.</p>
			{:else if due === undefined}
				<Spinner label="Reading what waits…" showLabel />
			{:else if !due.ok}
				<p class={NOTE}>What waits could not be read: {failedInWords(due)}.</p>
			{:else if due.data.record === null}
				<p>
					{due.data.complete
						? 'Nothing waits.'
						: `The table is not among the first ${figure(DUE_PAGES * DUE_PAGE_LIMIT)} that something waits on, and the rest was not read.`}
				</p>
			{:else}
				{@const { compaction, indices, version } = due.data.record}
				{#if compaction}
					<p>
						A compaction would rewrite {figure(compaction.candidate_fragments)} of its {plural(
							compaction.fragments,
							'file',
						)}.
					</p>
				{/if}
				{#each indices as index (index.name)}
					<p>The index <strong>{index.name}</strong> {lacks(index)}.</p>
				{/each}
				<p class={NOTE}>As counted at v{version}.</p>
			{/if}
		</div>
	</div>
	{#if jobs.length > 0}
		<CodeBlock.Root data-testid="health-jobs">
			<CodeBlock.Header>
				<CodeBlock.Title>What your job runs, in this order</CodeBlock.Title>
				<CodeBlock.Actions
					><CodeBlock.CopyButton value={calls} label="the calls" /></CodeBlock.Actions
				>
			</CodeBlock.Header>
			<CodeBlock.Content code={calls} aria-label="The calls of your job" />
		</CodeBlock.Root>
	{/if}
</section>
