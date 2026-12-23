<script lang="ts">
	// The day since which a grant stands, with the whole moment in its title. Shows nothing for a grant without a time.
	import { formatZoned } from '@ui-kit/core/utils';
	import { shortDay } from '#lib/moment.ts';

	let { at }: { at: string | null | undefined } = $props();
</script>

{#if at}
	<time datetime={at} title={formatZoned(at)} class="whitespace-nowrap tabular-nums"
		>{shortDay(at)}</time
	>
{/if}
