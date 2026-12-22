<script lang="ts">
	import { Activity } from '@lucide/svelte';
	import ControlEventsFeed from '#lib/admin/ControlEventsFeed.svelte';
	import RefusedEvents from '#lib/admin/RefusedEvents.svelte';
</script>

<svelte:head><title>Events · rask</title></svelte:head>

<div class="flex w-full flex-col gap-6 px-6 py-6">
	<header class="flex items-baseline gap-2.5">
		<Activity size={16} aria-hidden="true" />
		<h1 class="text-xl">Events</h1>
		<span class="text-muted-foreground text-[0.8125rem]"
			>What changed across the estate, and what the bus did not take</span
		>
	</header>
	<RefusedEvents />
	<ControlEventsFeed />
</div>
