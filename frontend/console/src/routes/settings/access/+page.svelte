<script lang="ts">
	// The access explorer, which covers every project, and what one person holds. Each keeps its own state in the address,
	// so a change of tab starts from an empty one.
	import { ShieldCheck } from '@lucide/svelte';
	import { goto } from '$app/navigation';
	import { resolve } from '$app/paths';
	import { page } from '$app/state';
	import Explorer from '#lib/access/Explorer.svelte';
	import PersonAccess from '#lib/access/PersonAccess.svelte';
	import DetailTabs from '#lib/data/DetailTabs.svelte';

	const tab = $derived(page.url.searchParams.get('tab') === 'person' ? 'person' : 'explorer');
	const selectTab = (next: string) =>
		goto(resolve(next === 'person' ? 'settings/access?tab=person' : 'settings/access'), {
			reset: false,
		});
</script>

<svelte:head><title>Users &amp; roles · rask</title></svelte:head>

<div class="flex w-full flex-col gap-3 px-6 py-6">
	<header class="flex items-baseline gap-2.5">
		<ShieldCheck size={16} />
		<h1 class="text-xl">Users &amp; roles</h1>
		<span class="text-muted-foreground text-[0.8125rem]">
			{tab === 'person'
				? 'everything granted to one person or account, and one way to take it all back'
				: 'the live authorization graph — ask what a subject can reach, who holds a permission, or why they hold it'}
		</span>
	</header>

	<DetailTabs tabs={['explorer', 'person']} active={tab} onselect={selectTab} />
	{#if tab === 'person'}<PersonAccess />{:else}<Explorer />{/if}
</div>
