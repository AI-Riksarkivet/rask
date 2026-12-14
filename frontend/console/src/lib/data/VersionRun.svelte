<script lang="ts">
	import Link from '#lib/Link.svelte';
	// The run behind one version of a table (ADR 0231): who made the commit, under which job and run,
	// when, and the tables it declared it read, each by its path at the version and on the branch it
	// read, linked to that commit on its own table's Versions tab while the table stands. What the
	// catalog's `provenance` door answers the reader is all it shows: an input the reader may not see is
	// left out by the catalog and said in one line.
	import { page } from '$app/state';
	import { scopeOf, tableHref } from '#lib/scope.ts';
	import { formatZoned } from '@riksarkivet/ui/utils';
	import * as Alert from '@riksarkivet/ui/alert';
	import { CopyButton } from '@riksarkivet/ui/copy-button';
	import * as Empty from '@riksarkivet/ui/empty';
	import { Spinner } from '@riksarkivet/ui/spinner';
	import { Subject } from '#lib/access/identity/index.ts';
	import { catalogPath } from '#lib/catalog-trail.ts';
	import { noRecordedCommit, versionSearch } from './provenance.ts';
	import { fetchVersionProvenance } from './remote/catalog.api.ts';

	let {
		table,
		version,
		branch = undefined,
	}: {
		table: string;
		version: number;
		/** The branch the version is on; absent for main. */
		branch?: string | undefined;
	} = $props();

	const read = $derived(
		fetchVersionProvenance(branch === undefined ? { table, version } : { table, version, branch }),
	);
	const answer = $derived(read.current);
</script>

<section class="mb-3" aria-labelledby="run-heading-{version}" data-testid="version-run">
	<h3 id="run-heading-{version}" class="m-0 mb-1.5 text-[11px] tracking-wider uppercase">Run</h3>
	{#if answer === undefined}
		<Spinner label="Loading the run…" showLabel />
	{:else if !answer.ok && noRecordedCommit(answer)}
		<Empty.Root size="sm" align="start" class="py-0">
			<Empty.Description class="group-data-[size=sm]/empty:text-sm"
				>The catalog recorded no run for this version.</Empty.Description
			>
		</Empty.Root>
	{:else if !answer.ok}
		<Alert.Root variant="destructive" size="sm" class="text-[0.8125rem]">
			<Alert.Title>
				The run could not be read ({answer.status === 0
					? 'the catalog did not answer'
					: `HTTP ${answer.status}`}): {answer.detail}
			</Alert.Title>
		</Alert.Root>
	{:else}
		{@const run = answer.data}
		<dl class="m-0 grid grid-cols-[max-content_1fr] gap-x-3 gap-y-0.5 text-[0.8125rem]">
			<dt class="text-muted-foreground text-[11px]">author</dt>
			<dd class="m-0"><Subject value={run.author} fallback="not recorded" /></dd>
			<dt class="text-muted-foreground text-[11px]">job</dt>
			<dd class="m-0 font-mono break-all">
				{#if run.job}{run.job_namespace ? `${run.job_namespace} / ${run.job}` : run.job}{:else}<span
						class="text-muted-foreground font-sans">not recorded</span
					>{/if}
			</dd>
			<dt class="text-muted-foreground text-[11px]">run</dt>
			<dd class="m-0">
				{#if run.run_id}
					<span class="inline-flex items-center gap-0.5">
						<span class="font-mono break-all select-all">{run.run_id}</span>
						<CopyButton value={run.run_id} label="run id" />
					</span>
				{:else}<span class="text-muted-foreground">not recorded</span>{/if}
			</dd>
			<dt class="text-muted-foreground text-[11px]">committed</dt>
			<dd class="m-0 font-mono tabular-nums">{formatZoned(run.committed_at)}</dd>
			<dt class="text-muted-foreground text-[11px]">read from</dt>
			<dd class="m-0">
				{#if run.inputs.length === 0}
					<span class="text-muted-foreground"
						>{run.complete ? 'no table' : 'no table that you can see'}</span
					>
				{:else}
					<ul class="m-0 list-none p-0">
						{#each run.inputs as input (input.uuid)}
							<li>
								{#if input.standing}
									<Link
										class="text-primary hover:underline"
										href={tableHref(
											scopeOf(page.params),
											input.name,
											versionSearch(input.version, input.branch),
										)}>{catalogPath(input.name)}</Link
									>
								{:else}
									<span>{catalogPath(input.name)}</span>
									<span class="text-muted-foreground">(no longer stands)</span>
								{/if}
								<span class="text-muted-foreground font-mono"
									>v{input.version}{input.branch ? ` @ ${input.branch}` : ''}</span
								>
							</li>
						{/each}
					</ul>
				{/if}
			</dd>
		</dl>
		{#if !run.complete}
			<p class="text-muted-foreground m-0 mt-1 text-sm" role="note" data-testid="run-incomplete">
				It also read tables you cannot see, which are left out.
			</p>
		{/if}
	{/if}
</section>
