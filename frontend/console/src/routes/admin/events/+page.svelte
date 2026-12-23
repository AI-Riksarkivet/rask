<script lang="ts">
	import { Radio } from '@lucide/svelte';
	import ControlEventsFeed from '#lib/admin/ControlEventsFeed.svelte';
	import PageHead from '#lib/PageHead.svelte';
	import RefusedEvents from '#lib/admin/RefusedEvents.svelte';
</script>

<svelte:head><title>Events · rask</title></svelte:head>

<div class="flex w-full flex-col gap-6 px-6 py-6">
	<PageHead icon={Radio} name="Events">
		What changed across the estate, and what the bus did not take.
	</PageHead>
	<RefusedEvents />
	<ControlEventsFeed />
</div>
