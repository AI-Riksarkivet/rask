<script lang="ts">
	// The day since which a grant stands, with the whole moment in its title. Shows nothing for a grant without a time.
	import { formatZoned } from '@ui-kit/core/utils';

	let {
		at,
		phone = false,
	}: {
		at: string | null | undefined;
		/** A line for a phone alone, whose tables have no room for a column of it. */
		phone?: boolean;
	} = $props();

	const moment = $derived(at ? formatZoned(at) : null);
	const day = $derived(moment?.split(' ')[0]);
</script>

{#snippet time()}
	<time datetime={at} title={moment} class="whitespace-nowrap tabular-nums">{day}</time>
{/snippet}

{#if day}
	{#if phone}
		<span class="text-muted-foreground block font-sans sm:hidden">since {@render time()}</span>
	{:else}
		{@render time()}
	{/if}
{/if}
