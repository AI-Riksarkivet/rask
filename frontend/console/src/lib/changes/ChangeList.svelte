<script lang="ts">
	// What happened: how much of it over time, what to keep of it, and the changes themselves by day. What is kept stands
	// in the address.
	import { onDestroy, type Snippet } from 'svelte';
	import { X } from '@lucide/svelte';
	import { Button } from '@ui-kit/core/button';
	import { SearchInput } from '@ui-kit/core/search-input';
	import * as ToggleGroup from '@ui-kit/core/toggle-group';
	import { goto } from '$app/navigation';
	import { page } from '$app/state';
	import BarChart from '#lib/chart/BarChart.svelte';
	import { clockTime, dayName, longDay } from '#lib/moment.ts';
	import NothingHere from '#lib/NothingHere.svelte';
	import { figure, plural } from '#lib/plural.ts';
	import type { Scope } from '#lib/scope.ts';
	import ChangeLine from './ChangeLine.svelte';
	import { KINDS, type Change, type Kind } from './change.ts';
	import { countIn, endOf, readSpan, spanInWords, spansFrom, tickOf, writeSpan } from './hours.ts';
	import { dayOf, linesOf, type Line } from './list.ts';
	import { changeNames } from './names.svelte.ts';
	import { searchable } from './words.ts';

	let {
		changes,
		project = null,
		kinds = true,
		border = null,
		notes,
		children,
	}: {
		/** As `settled` gives them. */
		changes: readonly Change[];
		/** The project they are of; `null` for the estate's. */
		project?: Scope;
		/** Whether to offer the kinds. */
		kinds?: boolean;
		/** The moment before which a part of the list is missing, and what to say there. */
		border?: { at: number; text: string } | null;
		/** What to know of the list as a whole, under the filters. */
		notes?: Snippet;
		/** After the last change. */
		children?: Snippet;
	} = $props();

	const LABELS: Readonly<Record<Kind, string>> = $derived({
		write: 'Writes',
		table: 'Tables',
		access: 'Access',
		namespace: 'Namespaces',
		project: project === null ? 'Projects and warehouses' : 'Warehouses',
		other: 'Other',
	});

	// svelte-ignore state_referenced_locally (the page makes a list of its own for each project)
	const names = changeNames(() => changes, project);

	let clock = $state(Date.now());
	$effect(() => {
		const timer = setInterval(() => (clock = Date.now()), 60_000);
		return () => clearInterval(timer);
	});
	/** A change can be newer than the last tick of the clock. */
	const now = $derived(Math.max(clock, changes[0]?.at ?? 0));

	const counts = $derived(Map.groupBy(changes, (c) => c.kind));
	const count = (kind: Kind): number => counts.get(kind)?.length ?? 0;
	const offered = $derived(
		KINDS.filter((k) => (k !== 'write' || project !== null) && (k !== 'other' || count(k) > 0)),
	);

	const asked = $derived(page.url.searchParams);
	const kind = $derived(
		kinds ? (offered.find((k) => k === asked.get('kind') && count(k) > 0) ?? null) : null,
	);
	const q = $derived((asked.get('q') ?? '').trim().toLowerCase());
	const span = $derived(readSpan(asked.get('at')));

	function ask(next: Partial<Record<'kind' | 'q' | 'at', string | null>>): void {
		const url = new URL(page.url.href);
		for (const [name, value] of Object.entries(next))
			if (value) url.searchParams.set(name, value);
			else url.searchParams.delete(name);
		// eslint-disable-next-line svelte/no-navigation-without-resolve -- the current page's own URL with other filters
		void goto(url, { replace: true, reset: false });
	}

	/** How long a person must stop typing before the search is made. */
	const PAUSE_MS = 200;
	let typed = $derived(asked.get('q') ?? '');
	let typing: ReturnType<typeof setTimeout> | undefined;
	onDestroy(() => clearTimeout(typing));
	function type(next: string): void {
		typed = next;
		clearTimeout(typing);
		typing = setTimeout(() => ask({ q: next.trim() === '' ? null : next }), PAUSE_MS);
	}

	const found = $derived(
		q === '' ? null : new Set(changes.filter((c) => searchable(c, names).includes(q))),
	);
	const kept = $derived(
		changes.filter((c) => (kind === null || c.kind === kind) && (found === null || found.has(c))),
	);

	const oldest = $derived(changes.at(-1)?.at ?? now);
	const spans = $derived(spansFrom(oldest, now));
	const bars = $derived.by(() => {
		const values = countIn(
			spans,
			kept.map((c) => c.at),
		);
		return spans.map((s, i) => ({
			key: writeSpan(s),
			name: spanInWords(s, now),
			value: values[i] ?? 0,
			tick: tickOf(spans, i, now),
		}));
	});
	const title = $derived(`Changes per ${spans[0]?.unit ?? 'hour'}`);

	const listed = $derived(
		span === null ? kept : kept.filter((c) => c.at >= span.from && c.at < endOf(span)),
	);

	/** `before` is what to say above it. */
	type Row = { line: Line; before: string | null };
	/** The days, newest first, each with its lines. What is said at the border stands before the first line beyond it. */
	const days = $derived.by(() => {
		let ahead = border;
		const each: { day: number; count: number; before: string | null; rows: Row[] }[] = [];
		for (const line of linesOf(listed)) {
			let before: string | null = null;
			if (ahead !== null && line.newest.at < ahead.at) {
				before = ahead.text;
				ahead = null;
			}
			const day = dayOf(line.newest.at);
			const last = each.at(-1);
			if (last?.day === day) {
				last.count += line.changes.length;
				last.rows.push({ line, before });
			} else each.push({ day, count: line.changes.length, before, rows: [{ line, before: null }] });
		}
		return each;
	});
</script>

{#snippet atBorder(text: string | null, Tag: 'p' | 'li')}
	{#if text !== null}
		<svelte:element
			this={Tag}
			class="text-muted-foreground bg-muted/50 m-0 rounded-sm px-3 py-2 text-sm"
			data-slot="list-border">{text}</svelte:element
		>
	{/if}
{/snippet}

{#if changes.length > 0}
	<div class="flex flex-col gap-4">
		<p class="text-muted-foreground m-0 flex flex-wrap gap-x-4 text-sm">
			<span class="text-foreground font-medium">{title}</span>
			<span data-testid="changes-reach"
				>The newest {plural(changes.length, 'change')}, since {longDay(oldest, now)}, {clockTime(
					oldest,
				)}</span
			>
		</p>
		<BarChart
			label={title}
			columns={['When', 'Changes']}
			{bars}
			words={(n) => plural(n, 'change')}
			chosen={span && writeSpan(span)}
			onchoose={({ key }) =>
				ask({ at: span !== null && key === writeSpan(span) ? null : String(key) })}
		/>
	</div>
	<div class="flex flex-col gap-3">
		<div class="flex flex-wrap items-center gap-2">
			{#if kinds}
				<ToggleGroup.Root
					label="Kind of change"
					value={kind ?? 'all'}
					onValueChange={(next) => ask({ kind: next === 'all' ? null : next })}
				>
					<ToggleGroup.Item value="all"
						>All <span class="tabular-nums">{figure(changes.length)}</span></ToggleGroup.Item
					>
					{#each offered as k (k)}
						<ToggleGroup.Item value={k} disabled={count(k) === 0}
							>{LABELS[k]} <span class="tabular-nums">{figure(count(k))}</span></ToggleGroup.Item
						>
					{/each}
				</ToggleGroup.Root>
			{/if}
			{#if span}
				{@const words = spanInWords(span, now)}
				<Button variant="secondary" aria-label="Remove {words}" onclick={() => ask({ at: null })}
					>{words} <X aria-hidden="true" size={14} /></Button
				>
			{/if}
			<SearchInput
				class="ml-auto w-64"
				label="Search a person or an object"
				value={typed}
				onValueChange={type}
			/>
		</div>
		{@render notes?.()}
	</div>
{:else}
	{@render notes?.()}
{/if}

{#if changes.length > 0 && days.length === 0}
	<div class="flex flex-wrap items-center gap-3">
		<NothingHere>None of these changes fits what you chose.</NothingHere>
		<Button variant="secondary" size="sm" onclick={() => ask({ kind: null, q: null, at: null })}
			>Show all changes</Button
		>
	</div>
{/if}
{#each days as { day, count: ofDay, before, rows } (day)}
	{@render atBorder(before, 'p')}
	<section aria-labelledby="day-{day}">
		<div class="border-border flex items-baseline justify-between gap-4 border-b pb-2">
			<h2 id="day-{day}" class="text-base">{dayName(day, now)}</h2>
			<span class="text-muted-foreground text-sm">{plural(ofDay, 'change')}</span>
		</div>
		<ul class="m-0 list-none p-0">
			{#each rows as row (row.line.changes.at(-1)?.key)}
				{@render atBorder(row.before, 'li')}
				<ChangeLine line={row.line} {names} clock />
			{/each}
		</ul>
	</section>
{/each}
{@render children?.()}
