<script lang="ts">
	// The newest commits the reader may see.
	import { formatZoned } from '@ui-kit/core/utils';
	import * as Alert from '@ui-kit/core/alert';
	import { Chip } from '@ui-kit/core/chip';
	import { Spinner } from '@ui-kit/core/spinner';
	import { RECENT_WINDOW } from '#lib/api/commit-feed.ts';
	import { eventFeed as store } from '#lib/dock/bench.svelte.ts';
	import NothingHere from '#lib/NothingHere.svelte';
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
		<ul class="m-0 list-none p-0">
			{#each store.commits as commit (commit.seq)}
				<li class="border-border/60 flex items-center gap-2 border-b px-3 py-1.5 text-sm">
					<Chip label={commit.state ?? 'dataset change'} />
					<span class="min-w-0 flex-1 truncate font-mono" title={commit.job ?? ''}
						>{commit.job ?? commit.tables.join(', ')}</span
					>
					<span class="text-muted-foreground text-xs tabular-nums"
						>{commit.at ? formatZoned(commit.at) : ''}</span
					>
				</li>
			{/each}
		</ul>
	{/if}
</div>
