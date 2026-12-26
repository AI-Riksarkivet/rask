<script lang="ts">
	// One line of the list: a change, or several alike that open to the single ones.
	import { ChevronRight, KeyRound, Pencil } from '@lucide/svelte';
	import { Button } from '@ui-kit/core/button';
	import { KIND_ICONS } from '#lib/kind-icons.ts';
	import Moment from '#lib/Moment.svelte';
	import { figure } from '#lib/plural.ts';
	import Sentence from '#lib/Sentence.svelte';
	import type { Change } from './change.ts';
	import type { Line } from './list.ts';
	import { itemOf, sentenceOf, textOf, type Names } from './words.ts';

	let {
		line,
		names,
		clock = false,
	}: {
		line: Line;
		names: Names;
		/** Under a heading that says the day: only the time, and before the sentence. */
		clock?: boolean;
	} = $props();

	/** How many of the single changes are shown until the reader asks for all. */
	const FIRST = 50;

	let open = $state(false);
	let all = $state(false);

	const pieces = $derived(sentenceOf(line.changes, names));
	const several = $derived(line.changes.length > 1);
	const shown = $derived(all ? line.changes : line.changes.slice(0, FIRST));

	function iconOf({ kind, of }: Change) {
		if (kind === 'write') return Pencil;
		if (kind === 'access') return KeyRound;
		if (kind === 'table' || kind === 'namespace') return KIND_ICONS[kind];
		return KIND_ICONS[of.kind === 'warehouse' ? 'warehouse' : 'project'];
	}
	const Icon = $derived(iconOf(line.newest));
</script>

<li class="border-border/50 border-b text-sm" data-slot="change-line">
	<div
		class={[
			'text-muted-foreground relative flex items-start gap-3 px-1 py-2',
			several && 'hover:bg-muted/50',
		]}
	>
		{#if clock}
			<span class="relative z-1 w-10 shrink-0"><Moment at={line.newest.moment} clock /></span>
		{/if}
		<Icon size={14} class="mt-0.75 shrink-0" aria-hidden="true" />
		<!-- What can be pointed at lies above the button, whose press takes the whole line. -->
		<p
			class="m-0 min-w-0 flex-1 [overflow-wrap:anywhere] [&_:is(a,strong)]:relative [&_:is(a,strong)]:z-1 [&_strong]:font-medium"
		>
			<Sentence {pieces} />
		</p>
		{#if several}
			<Button
				variant="ghost"
				size="icon-xs"
				class="-my-0.5 after:absolute after:inset-0 active:translate-none!"
				aria-expanded={open}
				aria-label="{open ? 'Close' : 'Open'}: {textOf(pieces)}"
				onclick={() => (open = !open)}
			>
				<ChevronRight class={['transition-transform', { 'rotate-90': open }]} aria-hidden="true" />
			</Button>
		{/if}
		{#if !clock}<span class="relative z-1 shrink-0"><Moment at={line.newest.moment} /></span>{/if}
	</div>
	{#if open && several}
		<div class="flex flex-col items-start gap-2 pr-1 pb-3 {clock ? 'pl-20' : 'pl-7.5'}">
			<ul
				class="text-muted-foreground m-0 grid w-full list-none grid-cols-[repeat(auto-fill,minmax(17rem,1fr))] gap-x-6 gap-y-1 p-0"
				aria-label="Single changes"
			>
				{#each shown as change (change.key)}
					<li class="flex min-w-0 gap-3">
						<Moment at={change.moment} clock />
						<span class="min-w-0 [overflow-wrap:anywhere] [&_strong]:font-medium"
							><Sentence pieces={itemOf(change, names)} /></span
						>
					</li>
				{/each}
			</ul>
			{#if shown.length < line.changes.length}
				<Button variant="secondary" size="sm" onclick={() => (all = true)}
					>Show all {figure(line.changes.length)}</Button
				>
			{/if}
		</div>
	{/if}
</li>
