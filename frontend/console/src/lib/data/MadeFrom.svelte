<script lang="ts">
	// What one version of a table was made from: the tables that were read, the job that ran, and the version. They stand in
	// a row, or from the top down where a row would leave no room for the names.
	import { ArrowDown } from '@lucide/svelte';
	import { page } from '$app/state';
	import { catalogPath, shortNames } from '#lib/catalog-trail.ts';
	import Link from '#lib/Link.svelte';
	import NothingHere from '#lib/NothingHere.svelte';
	import ObjectChip from '#lib/ObjectChip.svelte';
	import { Button } from '@ui-kit/core/button';
	import { scopeOf, type tableHref } from '#lib/scope.ts';
	import { versionName, versionSearch, type VersionProvenance } from './provenance.ts';

	let { run, hrefOf }: { run: VersionProvenance; hrefOf: typeof tableHref } = $props();

	/** Pixels: a chip's height, the room between two, and the width that the lines cross. */
	const ROW = 46;
	const GAP = 8;
	const ACROSS = 36;
	/** A commit may name 64. */
	const SHOWN = 6;

	const scope = $derived(scopeOf(page.params));
	const names = $derived(shortNames([run.table, ...run.inputs.map((input) => input.name)]));
	let all = $state(false);
	const inputs = $derived(all ? run.inputs : run.inputs.slice(0, SHOWN));
	/** The boxes on the left: the tables, and one that stands for those not shown or for none at all. */
	const boxes = $derived(inputs.length + (!run.complete || run.inputs.length === 0 ? 1 : 0));
	const height = $derived(boxes * ROW + (boxes - 1) * GAP);
</script>

{#snippet empty(words: string)}
	<span
		class="text-muted-foreground flex items-center rounded-lg border border-dashed px-2.5"
		style:height="{ROW}px">{words}</span
	>
{/snippet}

{#snippet downwards()}
	<ArrowDown
		size={16}
		class="text-muted-foreground my-1 justify-self-center @md:hidden"
		aria-hidden="true"
	/>
{/snippet}

{#if run.inputs.length === 0 && run.complete && !run.job}
	<NothingHere>No job and no source table were named when it was written.</NothingHere>
{:else}
	<div class="@container" data-testid="made-from">
		<div
			class="grid grid-cols-1 items-center @md:grid-cols-[minmax(0,1.2fr)_auto_minmax(0,1fr)_auto_auto]"
		>
			<ul class="m-0 flex min-w-0 list-none flex-col p-0" style:gap="{GAP}px">
				{#each inputs as input (input.uuid)}
					{@const chip = {
						kind: 'table',
						name: names.get(input.name) ?? input.name,
						title: catalogPath(input.name),
						oneLine: true,
					}}
					<li class="min-w-0">
						{#if input.standing}
							<Link
								class="focus-visible:ring-ring block rounded-lg no-underline outline-none focus-visible:ring-2"
								href={hrefOf(scope, input.name, versionSearch(input.version, input.branch))}
							>
								<ObjectChip
									{...chip}
									note={versionName(input.version, input.branch)}
									class="hover:border-primary hover:bg-primary/5 h-[46px] transition-colors"
								/>
							</Link>
						{:else}
							<ObjectChip
								{...chip}
								note="{versionName(input.version, input.branch)}, gone"
								class="h-[46px] border-dashed opacity-70"
							/>
						{/if}
					</li>
				{/each}
				{#if !run.complete}
					<li>{@render empty('Tables not shown')}</li>
				{:else if run.inputs.length === 0}
					<li>{@render empty('No source table named')}</li>
				{/if}
			</ul>
			<svg
				width={ACROSS}
				{height}
				viewBox="0 0 {ACROSS} {height}"
				class="text-muted-foreground hidden shrink-0 @md:block"
				aria-hidden="true"
			>
				{#each { length: boxes }, i (i)}
					{@const y = i * (ROW + GAP) + ROW / 2}
					<path
						d="M0 {y} C {ACROSS / 2} {y} {ACROSS / 2} {height / 2} {ACROSS} {height / 2}"
						fill="none"
						stroke="currentColor"
					/>
				{/each}
			</svg>
			{@render downwards()}
			{#if run.job}
				<ObjectChip
					kind="job"
					name={run.job}
					title={run.job_namespace ? `${run.job_namespace} / ${run.job}` : run.job}
					oneLine
					class="h-[46px]"
				/>
			{:else}
				{@render empty('No job named')}
			{/if}
			<svg
				width="28"
				height="8"
				viewBox="0 0 28 8"
				class="text-muted-foreground hidden shrink-0 @md:block"
				aria-hidden="true"
			>
				<path d="M0 4h26M21 .8l5 3.2-5 3.2" fill="none" stroke="currentColor" />
			</svg>
			{@render downwards()}
			<span
				class="border-primary bg-primary/10 flex items-center justify-self-center rounded-lg border px-2.5 whitespace-nowrap tabular-nums"
				style:height="{ROW}px">{versionName(run.version, run.branch)}</span
			>
		</div>
	</div>
	{#if run.inputs.length > SHOWN && !all}
		<Button variant="ghost" size="xs" class="self-start" onclick={() => (all = true)}
			>Show all {run.inputs.length} tables</Button
		>
	{/if}
	{#if !run.complete}
		<p class="text-muted-foreground" role="note" data-testid="run-incomplete">
			Some tables it was made from are not shown: you may not see them, or they no longer exist.
		</p>
	{/if}
{/if}
