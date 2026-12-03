<script lang="ts">
	/** The catalog's commit feed from the workbench's one feed, newest first. */
	import { formatZoned } from '@riksarkivet/ui/utils';
	import { RECENT_WINDOW } from '#lib/api/commit-feed.ts';
	import { eventFeed as store } from '#lib/dock/bench.svelte.ts';
</script>

<div class="h-full min-h-0 overflow-auto">
	{#if !store.settled}
		<p class="text-muted-foreground p-3 text-xs">Connecting to the commit feed…</p>
	{:else if store.failure !== null && store.commits.length === 0}
		<p class="text-muted-foreground p-3 text-xs">
			The commit feed could not be read: {store.failure}.
		</p>
	{:else if store.commits.length === 0}
		<p class="text-muted-foreground p-3 text-xs">
			None of the newest {RECENT_WINDOW} events is one you may see.
		</p>
	{:else}
		<ul class="m-0 list-none p-0">
			{#each store.commits as commit (commit.seq)}
				<li class="border-border/60 flex items-center gap-2 border-b px-3 py-1.5 text-xs">
					<span class="border-border text-muted-foreground rounded border px-1.5 text-[11px]"
						>{commit.state ?? 'dataset change'}</span
					>
					<span class="min-w-0 flex-1 truncate font-mono" title={commit.job ?? ''}
						>{commit.job ?? commit.tables.join(', ')}</span
					>
					<span class="text-muted-foreground text-[11px]"
						>{commit.at ? formatZoned(commit.at) : ''}</span
					>
				</li>
			{/each}
		</ul>
	{/if}
</div>
