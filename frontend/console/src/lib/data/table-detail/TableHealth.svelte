<script lang="ts">
	// The table's maintenance, read: its last pass (the table's tasks door), what is due on it (the estate's due
	// list, read in part, see `fetchTableDue`), and the policy in force. Changing the policy is behind the Settings
	// menu; compaction and index rebuilds are the reader's own compute, which the due list steers.
	import * as Alert from '@riksarkivet/ui/alert';
	import { Badge } from '@riksarkivet/ui/badge';
	import { Spinner } from '@riksarkivet/ui/spinner';
	import { formatZoned } from '@riksarkivet/ui/utils';
	import type { Policy } from '#lib/policies.ts';
	import {
		DUE_PAGE_LIMIT,
		DUE_PAGES,
		fetchLastPass,
		fetchTableDue,
	} from '../remote/table-health.api';

	let {
		table,
		policy,
		policyUnavailable,
	}: { table: string; policy: Policy | null; policyUnavailable: boolean } = $props();

	// Each read and its answer are separate deriveds: a derived does not track the state of a read it created.
	const passRead = $derived(fetchLastPass(table));
	const dueRead = $derived(fetchTableDue(table));
	const pass = $derived(passRead.current);
	const due = $derived(dueRead.current);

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
					<Badge variant={pass.data.outcome === 'ok' ? 'success' : 'destructive'}
						>{pass.data.outcome === 'ok' ? 'Succeeded' : 'Failed'}</Badge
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
			{:else if policy === null}
				<p class="text-[0.8125rem]">
					No policy of its own: its namespace’s policy applies, or else the estate’s defaults.
				</p>
				{#if due?.ok && due.data.record?.policy}
					<p class="text-muted-foreground text-[0.8125rem]">
						The last measure was governed by <span class="font-mono">{due.data.record.policy}</span
						>.
					</p>
				{/if}
			{:else}
				<dl class="grid grid-cols-[max-content_1fr] gap-x-3 gap-y-0.5 text-[0.8125rem]">
					<dt class="text-muted-foreground">Compaction</dt>
					<dd>
						{policy.compact_enabled === false
							? 'Off'
							: policy.compact_interval_hours
								? `At most every ${plural(policy.compact_interval_hours, 'hour')}`
								: 'On every sweep'}
					</dd>
					<dt class="text-muted-foreground">Rows per fragment</dt>
					<dd>{policy.target_rows_per_fragment ?? 'Lance’s default'}</dd>
					<dt class="text-muted-foreground">Old versions kept</dt>
					<dd>
						{[
							policy.retention_days ? `${plural(policy.retention_days, 'day')}` : null,
							policy.retain_versions ? `the newest ${policy.retain_versions}` : null,
						]
							.filter(Boolean)
							.join(' and ') || 'The estate’s default'}
					</dd>
				</dl>
			{/if}
		</div>
	</div>
</section>
