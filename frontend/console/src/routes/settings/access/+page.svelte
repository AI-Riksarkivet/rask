<script lang="ts">
	// What one person holds, and the access explorer, which covers every project. Each keeps its own state in the address,
	// so a change of tab starts from an empty one.
	import { Users } from '@lucide/svelte';
	import { goto } from '$app/navigation';
	import { resolve } from '$app/paths';
	import { page } from '$app/state';
	import Explorer from '#lib/access/Explorer.svelte';
	import PersonAccess from '#lib/access/PersonAccess.svelte';
	import DetailTabs from '#lib/data/DetailTabs.svelte';
	import PageHead from '#lib/PageHead.svelte';

	const tab = $derived(page.url.searchParams.get('tab') === 'explorer' ? 'explorer' : 'person');
	const selectTab = (next: string) =>
		goto(resolve(next === 'explorer' ? 'settings/access?tab=explorer' : 'settings/access'), {
			reset: false,
		});
</script>

<svelte:head><title>Users &amp; roles · rask</title></svelte:head>

<div class="flex w-full flex-col gap-3 px-6 py-6">
	<PageHead icon={Users} name="Users & roles">
		{tab === 'person'
			? 'Everything one person or account holds, in every project.'
			: 'Ask who can do what, and why, in every project. The answers come from the stored grants.'}
	</PageHead>

	<DetailTabs tabs={['person', 'explorer']} active={tab} onselect={selectTab} />
	{#if tab === 'person'}<PersonAccess />{:else}<Explorer />{/if}
</div>
