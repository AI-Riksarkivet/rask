<script lang="ts" module>
	export type Bar = {
		key: string | number;
		/** What the bar stands for, in full. */
		name: string;
		value: number;
		/** What the axis says where the bar begins. */
		tick: string | null;
	};
</script>

<script lang="ts">
	// Adapted from Baby UI's `bar-chart` and `chart` (https://github.com/kanakkholwal/baby-ui, Apache-2.0): one series of
	// upright bars with its axes, tooltip, keyboard and table, drawn in the design system's tokens. A bar can be pressed.
	import { scaleBand, scaleLinear } from 'd3-scale';
	import { figure } from '#lib/plural.ts';

	let {
		label,
		columns,
		bars,
		words,
		chosen = null,
		onchoose,
	}: {
		/** The chart's name. */
		label: string;
		/** The heads of the table a screen reader is given: what a bar stands for, and what its height counts. */
		columns: readonly [string, string];
		bars: readonly Bar[];
		/** A bar's value with its noun. */
		words: (value: number) => string;
		/** The `key` of the pressed bar, which stands out from the others. */
		chosen?: Bar['key'] | null;
		/** Called with the bar pressed. One without a height cannot be, unless it is the chosen one. */
		onchoose: (bar: Bar) => void;
	} = $props();

	const HEIGHT = 96;
	const WIDEST = 24;
	const GAP = 2;
	/** So that one change shows beside hundreds. */
	const LOWEST = 3;
	const ROUND = 4;
	const TICK_ROOM = 84;

	const uid = $props.id();
	let width = $state(0);
	let tipWidth = $state(0);
	let active = $state<number | null>(null);
	let byKey = $state(false);

	const x = $derived(
		scaleBand<number>()
			.domain(bars.map((_, i) => i))
			.range([0, width]),
	);
	const y = $derived(
		scaleLinear()
			.domain([0, Math.max(1, ...bars.map((bar) => bar.value))])
			.nice(2)
			.range([0, HEIGHT]),
	);
	const top = $derived(y.domain()[1] ?? 1);
	const thick = $derived(Math.max(1, Math.min(WIDEST, x.bandwidth() - GAP)));
	const leftOf = (i: number): number => (x(i) ?? 0) + (x.bandwidth() - thick) / 2;
	const heightOf = (value: number): number => (value === 0 ? 0 : Math.max(LOWEST, y(value)));

	/** The ticks that have room, taken from the last back. */
	const ticks = $derived.by(() => {
		const kept: { text: string; at: number }[] = [];
		for (const [i, { tick }] of [...bars.entries()].toReversed()) {
			if (tick === null) continue;
			const at = leftOf(i);
			const end = kept.at(-1)?.at ?? width;
			if (end - at >= TICK_ROOM) kept.push({ text: tick, at });
		}
		return kept;
	});

	const shown = $derived(active === null ? undefined : bars[active]);
	const pressable = (bar: Bar): boolean => bar.value > 0 || bar.key === chosen;
	const tipAt = $derived(
		active === null
			? 0
			: Math.max(0, Math.min(leftOf(active) + thick / 2 - tipWidth / 2, width - tipWidth)),
	);
	const summary = $derived.by(() => {
		const most = bars.reduce<Bar | undefined>(
			(best, bar) => (best === undefined || bar.value > best.value ? bar : best),
			undefined,
		);
		return most === undefined || most.value === 0
			? 'Nothing to show.'
			: `The most: ${words(most.value)}, ${most.name}. Arrow keys move between the bars, and Enter presses one.`;
	});

	function at(e: PointerEvent & { currentTarget: SVGSVGElement }): number {
		const over = e.clientX - e.currentTarget.getBoundingClientRect().left;
		return Math.max(0, Math.min(bars.length - 1, Math.floor(over / x.step())));
	}

	function onkeydown(e: KeyboardEvent): void {
		const last = bars.length - 1;
		if (last < 0) return;
		const step = Math.max(1, Math.ceil(bars.length / 10));
		if (e.key === 'Enter' || e.key === ' ') {
			if (shown === undefined) return;
			if (pressable(shown)) onchoose(shown);
		} else if (e.key === 'ArrowRight') active = active === null ? 0 : Math.min(last, active + 1);
		else if (e.key === 'ArrowLeft') active = active === null ? last : Math.max(0, active - 1);
		else if (e.key === 'PageDown') active = Math.min(last, (active ?? -1) + step);
		else if (e.key === 'PageUp') active = Math.max(0, (active ?? last + 1) - step);
		else if (e.key === 'Home') active = 0;
		else if (e.key === 'End') active = last;
		else if (e.key === 'Escape' && active !== null) active = null;
		else return;
		e.preventDefault();
		byKey = true;
	}
</script>

<!-- svelte-ignore a11y_no_noninteractive_tabindex, a11y_no_noninteractive_element_interactions -->
<div
	role="figure"
	aria-roledescription="bar chart"
	aria-label={label}
	aria-describedby="{uid}-summary"
	tabindex="0"
	{onkeydown}
	onblur={() => (active = null)}
	class="focus-visible:outline-ring flex gap-2 rounded-xs focus-visible:outline-2 focus-visible:outline-offset-4"
>
	<div
		class="text-muted-foreground relative w-9 shrink-0 text-right text-xs leading-none tabular-nums"
		style:height="{HEIGHT}px"
		aria-hidden="true"
	>
		<span class="absolute top-0 right-0">{figure(top)}</span>
		<span class="absolute right-0 bottom-0">0</span>
	</div>
	<div class="relative min-w-0 flex-1" bind:clientWidth={width}>
		<!-- The keyboard's way to press a bar is on the figure. -->
		<svg
			class={[
				'border-border block w-full overflow-hidden border-b',
				shown && pressable(shown) && 'cursor-pointer',
			]}
			height={HEIGHT + 1}
			aria-hidden="true"
			onpointermove={(e) => {
				byKey = false;
				active = at(e);
			}}
			onpointerleave={() => (active = null)}
			onclick={() => {
				if (shown && pressable(shown)) onchoose(shown);
			}}
		>
			{#if width > 0}
				{#each bars as bar, i (bar.key)}
					{@const high = heightOf(bar.value)}
					{#if active === i}
						<rect class="fill-muted" x={x(i)} y="0" width={x.bandwidth()} height={HEIGHT} />
					{/if}
					<!-- Its lower corners lie below the edge of the drawing, so that only the upper ones are round. -->
					<rect
						data-slot="bar"
						class={[
							'fill-primary transition-[y,height,opacity] duration-(--duration-slow) ease-(--ease-ui-out)',
							chosen !== null && chosen !== bar.key && 'opacity-35',
						]}
						x={leftOf(i)}
						width={thick}
						rx={Math.min(ROUND, thick / 2)}
						style:y="{HEIGHT - high}px"
						style:height="{high === 0 ? 0 : high + ROUND + 1}px"
					/>
				{/each}
			{/if}
		</svg>
		<div class="text-muted-foreground relative mt-1.5 h-4 text-xs leading-none" aria-hidden="true">
			{#each ticks as tick (tick.at)}
				<span class="absolute whitespace-nowrap" style:left="{tick.at}px">{tick.text}</span>
			{/each}
		</div>
		{#if shown}
			<div
				bind:clientWidth={tipWidth}
				data-slot="bar-tooltip"
				aria-hidden="true"
				class="bg-foreground text-background pointer-events-none absolute z-20 rounded-sm px-2.5 py-1.5 text-xs whitespace-nowrap"
				style:left="{tipAt}px"
				style:bottom="calc(100% + 0.25rem)"
			>
				<span class="font-medium">{words(shown.value)}</span>
				<span class="opacity-80">{shown.name}</span>
			</div>
		{/if}
		<div class="sr-only">
			<p id="{uid}-summary">{summary}</p>
			<table aria-label={label}>
				<thead>
					<tr
						>{#each columns as column (column)}<th scope="col">{column}</th>{/each}</tr
					>
				</thead>
				<tbody>
					{#each bars.filter((bar) => bar.value > 0) as bar (bar.key)}
						<tr><th scope="row">{bar.name}</th><td>{figure(bar.value)}</td></tr>
					{/each}
				</tbody>
			</table>
			<div aria-live="polite">{byKey && shown ? `${shown.name}: ${words(shown.value)}` : ''}</div>
		</div>
	</div>
</div>
