<script lang="ts">
	// A table's last maintenance pass, what is due on it, and the policy that governs it, read only; `MaintenanceSection`
	// changes the table's own policy.
	import * as Alert from '@ui-kit/core/alert';
	import { Badge } from '@ui-kit/core/badge';
	import { Spinner } from '@ui-kit/core/spinner';
	import { formatZoned } from '@ui-kit/core/utils';
	import { governedBy, type EffectivePolicy } from '#lib/policies.ts';
	import {
		DUE_PAGE_LIMIT,
		DUE_PAGES,
		fetchLastPass,
		fetchTableDue,
		type LastPass,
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
	const dueRead = $derived(fetchTableDue(table));
	const pass = $derived(passRead.current);
	const due = $derived(dueRead.current);

	const OUTCOME = {
		ok: { variant: 'success', label: 'Succeeded' },
		failed: { variant: 'destructive', label: 'Failed' },
		declined: { variant: 'secondary', label: 'Not fully maintained' },
	} as const satisfies Record<LastPass['outcome'], { variant: string; label: string }>;

	const STEP: Record<string, string> = {
		open: 'opening the table',
		refs: 'reading its branches and tags',
		maintain: 'compacting or optimizing',
		auto_cleanup: 'cleaning up old versions',
		'committed files': 'checking the committed files',
		pass: 'the pass itself',
	};

	function plural(n: number, word: string): string {
		return `${n} ${n === 1 ? word : word.endsWith('s') ? `${word}es` : `${word}s`}`;
	}
</script>

<section aria-labelledby="health-heading" class="flex flex-col gap-2" data-testid="table-health">
	<h2
		id="health-heading"
		class="text-muted-foreground text-[0.6875rem] tracking-[0.07em] uppercase"
	>
		Maintenance
	</h2>
	<div class="grid gap-3 md:grid-cols-3">
		<div class="bg-card flex flex-col gap-1.5 p-4" data-testid="health-last-pass">
			<h3 class="text-foreground text-sm">Last pass</h3>
			{#if pass === undefined}
				<Spinner label="Reading the last maintenance pass…" showLabel />
			{:else if !pass.ok}
				<p class="text-muted-foreground text-[0.8125rem]">
					The last pass could not be read (HTTP {pass.status}).
				</p>
			{:else if pass.data === null}
				<p class="text-muted-foreground text-[0.8125rem]">
					No maintenance pass has run on this table yet.
				</p>
			{:else}
				<p class="flex flex-wrap items-center gap-2 text-[0.8125rem]">
					<Badge variant={OUTCOME[pass.data.outcome].variant}
						>{OUTCOME[pass.data.outcome].label}</Badge
					>
					<span class="font-mono">{formatZoned(pass.data.attempted_at)}</span>
				</p>
				<p class="text-[0.8125rem]">{pass.data.summary}</p>
				{#if pass.data.outcome === 'failed'}
					<p class="text-muted-foreground text-[0.8125rem]">
						Failed while {STEP[pass.data.failed_at ?? 'pass'] ?? 'running'}{pass.data
							.error_class
							? ` (${pass.data.error_class})`
							: ''}{pass.data.consecutive_failures > 1
							? `, ${plural(pass.data.consecutive_failures, 'pass')} in a row`
							: ''}.
					</p>
				{/if}
			{/if}
		</div>

		<div class="bg-card flex flex-col gap-1.5 p-4" data-testid="health-due">
			<h3 class="text-foreground text-sm">What is due</h3>
			{#if due === undefined}
				<Spinner label="Reading what is due…" showLabel />
			{:else if !due.ok}
				<p class="text-muted-foreground text-[0.8125rem]">
					What is due could not be read (HTTP {due.status}).
				</p>
			{:else if due.data.record === null}
				<p class="text-[0.8125rem]">
					{due.data.complete
						? 'Nothing is due on this table.'
						: `Not among the first ${DUE_PAGES * DUE_PAGE_LIMIT} entries of the due list; the rest was not read.`}
				</p>
				<p class="text-muted-foreground text-[0.8125rem]">
					The due list shows only the tables you may maintain.
				</p>
			{:else}
				{@const record = due.data.record}
				<ul class="flex flex-col gap-1 text-[0.8125rem]">
					{#if record.compaction}
						<li>
							Compaction: {plural(record.compaction.candidate_fragments, 'fragment')} of {record
								.compaction.fragments} to merge, in {plural(record.compaction.tasks, 'task')}.
						</li>
					{/if}
					{#each record.indices as index (index.name)}
						<li>
							Index <span class="font-mono">{index.name}</span>: {plural(
								index.unindexed_rows,
								'row',
							)} not yet indexed, {plural(index.segments, 'segment')}.
						</li>
					{/each}
				</ul>
				<p class="text-muted-foreground text-[0.8125rem]">
					Measured at v{record.version}, {formatZoned(record.evaluated_at)}.
				</p>
			{/if}
		</div>

		<div class="bg-card flex flex-col gap-1.5 p-4" data-testid="health-policy">
			<h3 class="text-foreground text-sm">Policy in force</h3>
			{#if policyUnavailable}
				<Alert.Root variant="warning" size="sm">
					<Alert.Title>The table’s maintenance policy could not be read right now.</Alert.Title>
				</Alert.Root>
			{:else if effectivePolicy === null}
				<p class="text-muted-foreground text-[0.8125rem]">
					Which policy applies was not read for this table.
				</p>
			{:else}
				{@const policy = effectivePolicy}
				<p class="text-[0.8125rem]">{governedBy(policy)}</p>
				<dl class="grid grid-cols-[max-content_1fr] gap-x-3 gap-y-0.5 text-[0.8125rem]">
					<dt class="text-muted-foreground">Maintained</dt>
					<dd>
						{policy.compact_interval_hours
							? `At most every ${plural(policy.compact_interval_hours, 'hour')}`
							: 'On every pass'}
					</dd>
					<dt class="text-muted-foreground">Old versions kept</dt>
					<dd>
						{policy.cleanup_enabled
							? [
									policy.retention_days ? plural(policy.retention_days, 'day') : null,
									policy.retain_versions ? `the newest ${policy.retain_versions}` : null,
								]
									.filter(Boolean)
									.join(' and ')
							: 'All: none is cleaned up'}
					</dd>
					<dt class="text-muted-foreground">Compaction</dt>
					<dd>{policy.compact_enabled ? 'Listed when due' : 'Off'}</dd>
					<dt class="text-muted-foreground">Rows per fragment</dt>
					<dd>{policy.target_rows_per_fragment ?? 'Lance’s default'}</dd>
					<dt class="text-muted-foreground">Index updates</dt>
					<dd>{policy.optimize_indices_enabled ? 'Listed when due' : 'Off'}</dd>
				</dl>
			{/if}
		</div>
	</div>
</section>
