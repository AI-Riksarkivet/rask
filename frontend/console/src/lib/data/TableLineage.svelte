<script lang="ts">
	// The tables this one was written from and those written from it, with the jobs between, as far as the
	// reader may see.
	import { Spinner } from '@ui-kit/core/spinner';
	import * as ToggleGroup from '@ui-kit/core/toggle-group';
	import { leafSegment } from '#lib/api/identifiers.ts';
	import { catalogPath } from '#lib/catalog-trail.ts';
	import NothingHere from '#lib/NothingHere.svelte';
	import { plural } from '#lib/plural.ts';
	import ReadFailed from '#lib/ReadFailed.svelte';
	import { tableHref } from '#lib/scope.ts';
	import type { Piece } from '#lib/sentence.ts';
	import Sentence from '#lib/Sentence.svelte';
	import { partErrored, type PartError } from './catalog.ts';
	import {
		LINEAGE_MAX_DEPTH,
		lineageOf,
		stoppedShort,
		summaryOf,
		within,
		type LineageDirection,
		type LineageSummary,
	} from './lineage.ts';
	import LineageCanvas from './LineageCanvas.svelte';
	import type { VersionProvenance } from './provenance.ts';
	import { fetchTableLineage } from './remote/catalog.api.ts';

	let {
		table,
		lastWrite,
		frame = 'page',
		hrefOf = tableHref,
	}: {
		table: string;
		lastWrite: VersionProvenance | PartError | null;
		/** In a panel the tab above has the heading. */
		frame?: 'page' | 'panel';
		/** Where the other tables lead; their own pages unless given. */
		hrefOf?: typeof tableHref;
	} = $props();

	const lineageRead = (direction: LineageDirection) =>
		fetchTableLineage({ table, direction, depth: LINEAGE_MAX_DEPTH });
	const upRead = $derived(lineageRead('upstream'));
	const downRead = $derived(lineageRead('downstream'));
	const up = $derived(upRead.current);
	const down = $derived(downRead.current);
	const answers = $derived([up, down].flatMap((answer) => (answer?.ok ? [answer.data] : [])));
	const sides = $derived([
		{ read: upRead, what: 'What it was written from' },
		{ read: downRead, what: 'What was written from it' },
	]);

	const lineage = $derived(lineageOf(up?.ok ? up.data : null, down?.ok ? down.data : null));
	const summary = $derived(lineage === null ? null : summaryOf(lineage));
	const drawn = $derived(
		lineage !== null && (lineage.links.length > 0 || lineage.apart.length > 0),
	);
	const incomplete = $derived(answers.some(({ complete }) => !complete));
	const hiddenSource = $derived(up?.ok === true && !up.data.complete);
	const hiddenResult = $derived(down?.ok === true && !down.data.complete);

	const choices = $derived.by(() => {
		if (lineage === null) return [];
		const { steps, apart } = lineage;
		return [
			{ value: '1', label: '1 step', offered: steps >= 1 },
			{ value: '2', label: '2 steps', offered: steps >= 2 },
			{ value: 'all', label: 'All', offered: steps > 2 || apart.length > 0 },
		].filter(({ offered }) => offered);
	});
	let picked = $state<string | null>(null);
	const choice = $derived(
		choices.find(({ value }) => value === picked)?.value ?? choices[0]?.value ?? 'all',
	);
	const drawing = $derived(
		lineage === null ? null : within(lineage, choice === 'all' ? Infinity : Number(choice)),
	);

	const name = $derived(leafSegment(table));

	/** What the table was written from. */
	function writtenFrom(
		{ cloneOf, sources, readItself, jobs, someUnnamed, last }: LineageSummary,
		own: Piece,
	): Piece[] {
		const clone: Piece[] =
			cloneOf === null
				? []
				: [
						own,
						' is a clone of ',
						{ words: leafSegment(cloneOf.name), title: catalogPath(cloneOf.name) },
						'. ',
					];
		if (last === null) {
			if (cloneOf !== null) return clone;
			return hiddenSource
				? [own, ' is written from tables that are not shown. ']
				: ['No source table is named for ', own, '. '];
		}
		const from = [
			...(sources > 0 ? [plural(sources, 'table')] : []),
			...(readItself ? ['an earlier version of itself'] : []),
		];
		const [job, ...others] = jobs;
		const by: Piece[] =
			job === undefined
				? []
				: others.length > 0
					? [` by ${jobs.length} jobs`]
					: [' by the job ', { words: job }];
		return [
			...clone,
			own,
			` is written from ${from.join(' and ')}`,
			...by,
			...(someUnnamed && by.length > 0 ? [' and by writes that named no job'] : []),
			', last on ',
			{ at: last },
			'. ',
		];
	}

	/** What was written from the table. */
	function writtenInto({ written }: LineageSummary): string {
		if (written > 0)
			return `${plural(written, 'table')} ${written === 1 ? 'is' : 'are'} written from it.`;
		return hiddenResult
			? 'Tables that are not shown are written from it.'
			: 'No other table names it as a source.';
	}

	// Where one side could not be read, the sentence says what the other answered.
	const sentence = $derived(
		summary === null || !(drawn || incomplete || answers.length === 1)
			? null
			: [
					...(up?.ok ? writtenFrom(summary, { words: name }) : []),
					...(down?.ok ? [writtenInto(summary)] : []),
				],
	);
	const lastJob = $derived(partErrored(lastWrite) ? null : (lastWrite?.job ?? null));
</script>

<section class="flex flex-col gap-3" aria-labelledby="lineage-heading" data-testid="table-lineage">
	<div class="flex items-start gap-4">
		<div class="flex min-w-0 flex-col gap-1">
			<h2 id="lineage-heading" class={['text-base', { 'sr-only': frame === 'panel' }]}>Lineage</h2>
			{#if sentence !== null}
				<p class="max-w-[100ch] text-sm" data-testid="lineage-sentence">
					<Sentence pieces={sentence} />
				</p>
			{/if}
		</div>
		{#if choices.length > 1}
			<ToggleGroup.Root
				label="How far to show"
				size="sm"
				class="ml-auto shrink-0"
				bind:value={() => choice, (next) => (picked = next)}
			>
				{#each choices as { value, label } (value)}
					<ToggleGroup.Item {value}>{label}</ToggleGroup.Item>
				{/each}
			</ToggleGroup.Root>
		{/if}
	</div>

	{#each sides as { read, what } (what)}
		{#if read.current?.ok === false}
			<ReadFailed {what} failure={read.current} onretry={() => void read.refresh()} />
		{/if}
	{/each}

	{#if up === undefined || down === undefined}
		<Spinner label="Reading the lineage…" showLabel />
	{:else if lineage !== null}
		{#if drawn && drawing !== null}
			<LineageCanvas {drawing} own={lineage.root} {hrefOf} />
		{:else if answers.length === 2 && !incomplete}
			<NothingHere data-testid="lineage-empty">
				{#if lastWrite === null || partErrored(lastWrite)}
					No source table is recorded for <strong>{name}</strong>, and no other table names
					<strong>{name}</strong> as a source.
				{:else if lastJob !== null}
					The job <strong>{lastJob}</strong> did not name the tables it read when it wrote
					<strong>{name}</strong>, and no other table names <strong>{name}</strong> as a source.
				{:else}
					The last write of <strong>{name}</strong> names no job and no source table, and no other
					table names <strong>{name}</strong> as a source.
				{/if}
				Once a job names the tables it reads, they are drawn here.
			</NothingHere>
		{/if}
		{#if incomplete}
			<p class="text-muted-foreground text-sm" role="note" data-testid="lineage-incomplete">
				Some tables are not shown: you may not see them{answers.some(stoppedShort)
					? `, they no longer exist, or they lie more than ${LINEAGE_MAX_DEPTH} steps away`
					: ', or they no longer exist'}.
			</p>
		{/if}
	{/if}
</section>
