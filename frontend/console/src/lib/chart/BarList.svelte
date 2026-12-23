<script lang="ts" module>
	export type BarRow = {
		key: string;
		name: string;
		/** What else the name needs, in small print after it. */
		note?: string | undefined;
		value: number;
		href: string;
	};
</script>

<script lang="ts">
	// Bars that lie on their side, one a line, each a link: its name, a bar as long as its share of the longest, and its
	// number at the bar's end. The names take the room they need, up to a little more than half.
	import type { Component } from 'svelte';
	import Link from '#lib/Link.svelte';
	import { figure } from '#lib/plural.ts';

	let {
		label,
		icon: Icon,
		rows,
		most,
		words,
	}: {
		label: string;
		icon: Component<{ class?: string; 'aria-hidden'?: 'true' }>;
		rows: readonly BarRow[];
		/** The value of the longest bar, which may be of a row that is not drawn. */
		most: number;
		/** A value with its noun. */
		words: (value: number) => string;
	} = $props();
</script>

<ul
	class="m-0 grid list-none grid-cols-[fit-content(58%)_minmax(0,1fr)] p-0 text-sm"
	aria-label={label}
>
	{#each rows as row (row.key)}
		<li class="col-span-2 grid grid-cols-subgrid">
			<Link
				href={row.href}
				class="hover:bg-muted/50 focus-visible:outline-ring col-span-2 -mx-1 grid grid-cols-subgrid items-center gap-x-4 rounded-xs px-1 py-1.5 focus-visible:outline-2"
			>
				<span class="flex min-w-0 items-center gap-2">
					<Icon class="text-muted-foreground size-3.5 shrink-0" aria-hidden="true" />
					<span class="truncate" title={row.name}>{row.name}</span>
					{#if row.note}<span class="text-muted-foreground shrink-0 text-xs">{row.note}</span>{/if}
				</span>
				<span class="flex min-w-0 items-center gap-2 pr-10">
					<span
						data-slot="bar"
						class="bg-primary h-2.5 min-w-1 shrink-0 rounded-r-xs"
						style:width="{(row.value / Math.max(1, most)) * 100}%"
					></span>
					<span class="tabular-nums" aria-hidden="true">{figure(row.value)}</span>
					<span class="sr-only">{words(row.value)}</span>
				</span>
			</Link>
		</li>
	{/each}
</ul>
