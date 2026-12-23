<script lang="ts">
	// One grant that reaches someone: a sentence about it, the path where it is drawn, and since when it holds.
	import type { Snippet } from 'svelte';
	import { capitalised } from '#lib/capitalised.ts';
	import AccessPath from './AccessPath.svelte';
	import { endsInWords } from './levels.ts';
	import Since from './Since.svelte';
	import type { Step } from './way-words.ts';
	import type { StoredGrant } from './ways.ts';

	let {
		text,
		grant,
		steps = null,
		children,
	}: {
		text: string;
		grant: StoredGrant;
		steps?: readonly Step[] | null;
		/** What a reader can go to or do from here. */
		children?: Snippet;
	} = $props();

	const ends = $derived(endsInWords(grant.expiresAt, Date.now()));
</script>

<section class={['flex flex-col', steps ? 'gap-3' : 'gap-1.5']}>
	<p class="m-0">{text}</p>
	{#if steps}<AccessPath {steps} />{/if}
	<div class="text-muted-foreground flex flex-wrap items-center gap-x-4 gap-y-1.5 empty:hidden">
		{#if grant.since}<span>Since <Since at={grant.since} /></span>{/if}
		{#if ends}<span>{capitalised(ends)}</span>{/if}
		{@render children?.()}
	</div>
</section>
