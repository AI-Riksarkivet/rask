<script lang="ts">
	// The day since which a grant stands, with the whole moment in its title. Shows nothing for a grant without a time.
	import { formatZoned } from '@ui-kit/core/utils';

	let { at }: { at: string | null | undefined } = $props();

	const moment = $derived(at ? formatZoned(at) : null);
</script>

{#if moment}
	<time datetime={at} title={moment} class="whitespace-nowrap tabular-nums"
		>{moment.split(' ')[0]}</time
	>
{/if}
