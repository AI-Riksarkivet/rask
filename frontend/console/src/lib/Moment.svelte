<script lang="ts">
	// A moment in short, with the whole of it in its title.
	import { formatZoned } from '@ui-kit/core/utils';
	import { shortMoment } from './moment.ts';

	let { at }: { at: string } = $props();
</script>

<time datetime={at} title={formatZoned(at)} class="whitespace-nowrap tabular-nums"
	>{shortMoment(at)}</time
>
