<script lang="ts">
	// A moment in short, with the whole of it in its title.
	import { formatZoned } from '@ui-kit/core/utils';
	import { clockTime, shortMoment } from './moment.ts';

	let {
		at,
		clock = false,
	}: {
		at: string;
		/** Only the time, under a heading that says the day. */
		clock?: boolean;
	} = $props();
</script>

<time datetime={at} title={formatZoned(at)} class="whitespace-nowrap tabular-nums"
	>{clock ? clockTime(at) : shortMoment(at)}</time
>
