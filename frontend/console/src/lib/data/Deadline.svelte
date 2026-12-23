<script lang="ts">
	// Until when something dropped can be restored, and how long that is from now.
	import Moment from '#lib/Moment.svelte';
	import { timeLeft } from './trash.ts';

	let { at }: { at: string } = $props();
</script>

<Moment {at} /> ({timeLeft(at)})
