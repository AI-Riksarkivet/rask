<script lang="ts">
	import Link, { TEXT_LINK } from './Link.svelte';
	import Moment from './Moment.svelte';
	import type { Piece } from './sentence.ts';

	let { pieces }: { pieces: readonly Piece[] } = $props();
</script>

{#each pieces as piece, i (i)}
	{#if typeof piece === 'string'}{piece}{:else if 'at' in piece}
		{#if piece.href}
			<Link class={['text-foreground', TEXT_LINK]} href={piece.href}><Moment at={piece.at} /></Link>
		{:else}<Moment at={piece.at} />{/if}
	{:else if piece.href}
		<Link class={['text-foreground', TEXT_LINK]} title={piece.title} href={piece.href}
			>{piece.words}</Link
		>
	{:else}<strong class="text-foreground" title={piece.title}>{piece.words}</strong>{/if}
{/each}
