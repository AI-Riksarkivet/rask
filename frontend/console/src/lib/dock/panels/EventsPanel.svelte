<script lang="ts">
	/** The catalog's commit feed from the workbench's one feed, newest first. */
	import { formatZoned } from '@riksarkivet/ui/utils';
	import * as Alert from '@riksarkivet/ui/alert';
	import { Chip } from '@riksarkivet/ui/chip';
	import * as Empty from '@riksarkivet/ui/empty';
	import { Spinner } from '@riksarkivet/ui/spinner';
	import { RECENT_WINDOW } from '#lib/api/commit-feed.ts';
	import { eventFeed as store } from '#lib/dock/bench.svelte.ts';
</script>

<div class="h-full min-h-0 overflow-auto" data-slot="events-panel">
	{#if !store.settled}
		<Spinner class="p-3" label="Connecting to the commit feed…" showLabel />
	{:else if store.failure !== null && store.commits.length === 0}
		<Alert.Root variant="destructive" size="sm" class="text-[0.8125rem]">
			<Alert.Title>The commit feed could not be read: {store.failure}.</Alert.Title>
		</Alert.Root>
	{:else if store.commits.length === 0}
		<Empty.Root size="sm" align="start" class="p-3">
			<Empty.Title>
				None of the newest {RECENT_WINDOW} events is one you may see.
			</Empty.Title>
		</Empty.Root>
	{:else}
		<ul class="m-0 list-none p-0">
			{#each store.commits as commit (commit.seq)}
				<li class="border-border/60 flex items-center gap-2 border-b px-3 py-1.5 text-[0.8125rem]">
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
