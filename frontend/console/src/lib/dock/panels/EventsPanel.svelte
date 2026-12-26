<script lang="ts">
	// The newest commits the reader may see, in the words of a project's Activity.
	import * as Alert from '@ui-kit/core/alert';
	import { Spinner } from '@ui-kit/core/spinner';
	import { RECENT_WINDOW } from '#lib/api/commit-feed.ts';
	import { changeOfFeed } from '#lib/changes/change.ts';
	import ChangeLine from '#lib/changes/ChangeLine.svelte';
	import { linesOf, settled } from '#lib/changes/list.ts';
	import { changeNames } from '#lib/changes/names.svelte.ts';
	import { benchHref, eventFeed as store } from '#lib/dock/bench.svelte.ts';
	import NothingHere from '#lib/NothingHere.svelte';
	import { plural } from '#lib/plural.ts';

	const changes = $derived(store.commits.map(changeOfFeed));
	const lines = $derived(linesOf(settled(changes.filter((change) => change !== null))));
	const unreadable = $derived(changes.filter((change) => change === null).length);
	const names = { ...changeNames(() => []), toTable: benchHref };
</script>

<div class="h-full min-h-0 overflow-auto" data-slot="events-panel">
	{#if !store.settled}
		<Spinner class="p-3" label="Connecting to the commit feed…" showLabel />
	{:else if store.failure !== null && store.commits.length === 0}
		<Alert.Root variant="destructive" size="sm" class="text-sm">
			<Alert.Title>The commit feed could not be read: {store.failure}.</Alert.Title>
		</Alert.Root>
	{:else if store.commits.length === 0}
		<NothingHere class="p-3">
			None of the newest {RECENT_WINDOW} events is one you may see.
		</NothingHere>
	{:else}
		{#if unreadable > 0}
			<p class="text-muted-foreground m-0 px-3 pt-2 text-sm">
				{plural(unreadable, 'event')} could not be read, and {unreadable === 1 ? 'is' : 'are'} not in
				this list.
			</p>
		{/if}
		<ul class="m-0 list-none px-2 py-0" aria-label="Newest commits">
			{#each lines as line (line.changes.at(-1)?.key)}
				<ChangeLine {line} {names} />
			{/each}
		</ul>
	{/if}
</div>
